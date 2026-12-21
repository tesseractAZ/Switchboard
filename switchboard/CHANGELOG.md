# Changelog

Recent releases. Releases up to 0.124.0 are in the
[changelog archive](https://github.com/tesseractAZ/Switchboard/blob/main/switchboard/CHANGELOG-ARCHIVE.md).

## 0.130.9

**An outside-line alert is kept across an add-on restart. It and the
phone-outage and device-health alerts are saved before their cards are posted,
so a stop in between no longer loses one.**

- **The outside line.** Its alert was in memory only, and its recovery card was
  kept for an hour. A line that registered again while the add-on restarted, or
  whose recovery card was refused for longer, left "outside line down" in the
  notification drawer for good. It now has a latch of its own, with the phone
  outage's rules: an alert that was shown is not raised twice, one not recorded
  as shown, or more than 7 days old, is raised again if the line is still down,
  and the first check that finds the line registered closes any whose card may
  be up. The recovery is retried for up to 7 days, across restarts. An alert
  raised by 0.130.8 or earlier is in no latch: if the line registers before it
  is raised again, its card stays until it is dismissed.
- **Saved before the post.** The phone-outage latch was saved once its card and
  push had been answered, up to 10 seconds later, and the device-health latches
  at the end of the check. After a stop in between, a card that had landed
  could stay up for good, and an alert soon after a recovery could be held.
  Before an alert is posted or retried, its latch now says that the card may be
  up; the recovery of an alert that was shown is saved as cleared, with its
  close owed.
- **After such a stop**, an alert not recorded as shown is raised again if its
  condition is still there, and a recovery saved as cleared is posted again as
  a late close, without a "phones back" push that had not gone out.
- **A phone-outage latch that could not be saved** is tried again each cycle. It
  was tried once, and a stale one could hold back the next outage.
- **Texts.** "Outside line down" says a re-register was sent only when one was.
  A restored alert or close is "not recorded as shown", not "not confirmed": a
  stop can come after Home Assistant accepted the card.

## 0.130.8

**A due wake-up rings before anything is posted to Home Assistant, and a
wake-up calendar that could not be read is no longer logged as empty.**

- **Rings first.** The scheduler posted waiting cards and undelivered-wake-up
  alerts ahead of calls due on the same pass. A Home Assistant that takes a
  request and does not answer can hold each post for 5 seconds, so the wake-up
  rang up to that much late per post. A pass now places every call, then posts.
- **The verdict is timed from the ring.** `wakeup_retry_seconds` was counted from
  the start of the pass, so after enough posts a ring was judged while its
  phone still rang: no second ring, and a critical alert. It is now counted
  from when the phone system accepts the ring.
- **One call per room and pass.** A room rung a second time was also rung for a
  later wake-up due on that pass if its phone did not yet read as ringing. The
  later one now waits.
- **Missed-wake-up notifications.** A pass stops at the first one not accepted,
  and the next pass starts with the one after it.
- **The calendar.** One not read is logged as `SKIPPED`, not `nothing due`; one
  read, with nothing to speak, as `no event to read out`.

## 0.130.7

**A recovery is now kept until its card lands, for up to 7 days and across
add-on restarts. A "phones back" push follows only a "phones down" push that
may have arrived.**

- **The close is owed until it lands.** The device-health and phone-outage
  latches were cleared the moment a recovery fired. A recovery card refused or
  unanswered and lost with a restart, given up on after its hour, or not sent
  while alerts were off left the alert card in the drawer for good. While one
  may be there, the recovery card is now retried each cycle for an hour, then
  hourly, until 7 days after the clear, and the latch keeps it across a restart.
- **What a restart does with it.** With alerts on, the restarted monitor posts
  the close at once, in the past tense: when the alert cleared (or lapsed),
  for the phone outage any phones the recovery found still down (a list over
  190 characters: that enough came back), and that no card saying so was
  confirmed as shown. A condition still there raises a new alert over it. With alerts off, the log says nothing
  is posted until they are on. A close from before a host reboot is not
  posted. One not accepted within 7 days is given up on, then or at the next
  start, with a log line saying the alert card may still be there (more
  than a year on, it is ignored as malformed).
- **The outage alert's channels.** The latch now lists the channels the alert
  may be out on, so a "phones unreachable" card that never landed is not taken
  for one in the drawer, and "phones back" is pushed only after a "phones down"
  push that was delivered or got no answer.
- **Not covered.** A recovery refused or unanswered under 0.130.6 just before
  the update was already cleared from its latch. An outage alert saved as
  shown by 0.130.6 lists no channels, so its "phones back" is pushed.

## 0.130.6

**After an add-on restart, an alert whose card Home Assistant never confirmed
is raised again if its condition is still there, or closed by its recovery if
not. A kept alert's note gives the date of a time from an earlier day.**

- **An unconfirmed alert is no longer forgotten at a restart.** Since 0.130.5 a
  post that Home Assistant took and did not answer counts as sent and not
  confirmed: the card may be in the notification drawer, or not. The
  device-health and link-health alert latches recorded such an alert as not
  shown, so a restart ignored it, and when the device or the phones came back,
  a card that had landed stayed. The latches now record it as unconfirmed, and
  for the phone outage alert they also record which channels: the card, the
  phone push, or both.
- **What a restart does with it.** On the same host boot, the alert is raised
  again if its condition is still there, as an alert that was never shown would
  be. If that post is refused too, it stays unconfirmed, so a later restart
  still closes it. Otherwise its usual recovery closes it, and the recovery
  card adds that the latest alert was not confirmed as shown. The outage
  alert's recovery goes only on the channels whose 'down' may have landed. This
  also covers a card refused at first whose re-post got no answer, and a
  worsening refused over an earlier card that landed, which was also saved as
  never shown before. An alert raised before a host reboot is still not
  restored.
- **A kept alert names the day of an earlier time.** A late or replacing alert
  gives each time as `HH:MM`. A time from an earlier day than the post now
  carries its date (`19:00 on Mon 14 Dec`), because an episode, or a dropped
  alert remembered for 12 hours, can run past midnight.

## 0.130.5

**A scene, light, announcement or assistant request that Home Assistant took
and did not answer in time is reported as sent and not confirmed, not as
unreachable, and the add-on does not send it again.**

- **A device action that Home Assistant was slow to answer is no longer
  reported as not done.** Home Assistant answers a service call only once it
  has carried it out; a scene, once every light in it has answered. At 04:00 on
  2026-12-15 the wake-up scene took 5.7 seconds, with one Z-Wave light coming
  on from off; every light came on, and the log said
  `scene … NOT fired … could not be reached`.
  - Scenes, lights, speakers and the assistant now get up to 15 seconds to
    answer. Reads, notifications and pushes keep 5 seconds: they wait on no
    device, and the wake-up scheduler posts its notifications before it rings
    the wake-ups that are due.
  - A device action sent and not answered in that time is reported as such:
    the wake-up log says `scene <scene> sent … so whether it ran is not
    known`, the light and announcement codes and the assistant say it was sent
    and has not been confirmed, the dashboard's light button shows **Sent**,
    the console's lights view says `sent, not confirmed yet`, and the
    assistant's ledger marks the turn `no_reply`. None of them claims Home
    Assistant could not be reached. The dashboard keeps the button busy until
    the answer comes and the note on it through the grid's refresh; a
    **Failed** button is put back, so clicking it again asks for the same.
- **A request that was sent never goes on to the Supervisor's second
  address.** A slow answer used to be handled like a refused connection: with
  no address cached yet, the same request was sent again to the second
  address, so a slow scene or light could be switched twice. Only a request
  that never left (a failed connection or name lookup) moves on now.
  Device-health, link-health and wake-up alerts are still kept and posted
  again later when Home Assistant does not accept them, or does not answer
  (logged, and re-posted, as not confirmed); each has a fixed id, so the
  second post replaces the first. An
  unanswered outage push is logged as sent, not as not delivered.
- A read that gets no answer is treated as no data, as before. A phone feature
  that has had no answer from Home Assistant yet then stops asking it for 20
  seconds, as when it cannot be reached, so several reads wait once.
- The log line is `[ha_client] Home Assistant did not answer <method> <path>
  within <n> s (through the broker); it may still have carried it out` from a
  phone feature. The dashboard and the other processes that hold the token
  leave out `(through the broker)`, and it reads `from the broker` when the
  broker itself has not answered. A connection that closed first gives
  `: the connection ended after <n> s` in place of `within <n> s`. A read
  leaves out the last clause, and a push to a phone does not name the phone.
  The broker's hourly `traffic over` line counts these requests under
  `noreply`, apart from `unreachable`.
- The troubleshooting and gateway references now say a gateway restart leaves
  `Removed contact … due to request` on some or all of its ports: the
  reference gateway's weekly reboots have left it on four, six and eight of
  eight.

## 0.130.4

**The gateway reads `unknown`, not "8 of 8 up", right after an add-on restart,
and an alert is not cleared by ports Asterisk has not checked yet.**

- **A gateway port Asterisk has not checked yet now counts as up only in
  steady state.** That is a port that has just registered again beside ports
  that answer, with the device-health poller past its first six minutes and no
  gateway alert out. Any other reading with such a port is `unknown`.
  - v0.130.3 treated these ports as no reading only where counting them down
    made the gateway `critical`. In the poller's first six minutes all ports
    down reads `degraded`, so after an add-on restart, with every port
    unchecked, the gateway was published `ok`, 8 of 8 up, until the next
    reading. A gateway already down at the restart would have looked healthy
    for up to two minutes. No alert was sent either way.
  - With a `degraded` alert out, a reading where the alert's ports were
    unchecked and the others answered read `ok`. It sent a recovery, then the
    same alert again (found in review, not seen live).
  - A gateway that comes back registers its ports afresh, so its recovery now
    goes out on the reading after that, once Asterisk has checked them.

## 0.130.3

**Dialling `32` while a wake-up rings plays that wake-up, a time for tomorrow is
read back as tomorrow, an unanswered ring says how it ended, and a restart no
longer reads every phone as unavailable.**

- **Dialling `32` from the ringing room plays the wake-up on that call.** The
  call found nothing set, because a ringing wake-up's entry is already used up,
  so it asked for a time: a handset that dialled `32` a minute into its ring and
  said nothing was rung again a minute later. The call now stops the ring and
  plays the scene, greeting, time and weather (without the repeat), then asks
  once for a new time; silence sets nothing. A call after the ring stopped but
  before the scheduler judged it does the same, and one during the wait for a
  room on a call starts that wait again. Hanging up before the greeting leaves
  the ring to be judged as before, and the alert then says so. The ledger gets
  a `dialled-in` row.
- **A time already past is read back as tomorrow.** During a 6:10 ring, "six oh
  five" sets 6:05 the next morning, and the read-back named only the time. Every
  read-back of a time on a later date now ends with "tomorrow".
- **A time for tomorrow set during the ring is not a snooze.** Where that rule
  still applies (a call that could not read the ledger), a set for tomorrow no
  longer stands this morning's alarm down, and the Log tab says why, once per
  ring. A cancel or a same-day time earlier in the ring still does.
- **A ring nobody answered says how it ended.** The ledger gets a `ring-ended`
  row with Asterisk's reason: `no-answer`, `busy`, `congestion`, `hung-up`,
  `failed` (which includes a ring a call to `32` stopped) or `other`. Ring rows
  also carry `window_s`, how long a call to `32` can still take the ring.
- **A restart no longer reads every phone as unavailable.** In the first link
  sample after a restart Asterisk has checked none of the registrations it
  saved (`NonQualified`), and each phone was read as unreachable: every link
  sensor and both rollups showed unavailable for about 16 s. Such a phone now
  reads `unknown`, is listed in `pending_exts`, and holds the start-up checks
  until it answers; a phone whose check fails reads unavailable as before. A
  sample with such a phone is no evidence for the outage alerts either way, so
  the gateway reads `unknown` when those ports could be hiding a gateway that
  is down.

## 0.130.2

**A wake-up time said twice or corrected aloud is set right, a battery that could
not be read no longer clears its own alert, and a failed cordless login says
why.**

- **A wake-up time said twice is that time.** "Six thirty. Six thirty a.m." set
  6:36, and "Six a.m. Six a.m." 6:06: the reply was read left to right, and the
  repeat was taken for minutes. A number that is also minutes still makes a time
  of its own ("ten ten" is 10:10).
- **A wake-up time corrected aloud is the last one said.** "Seven thirty, no, six
  thirty a.m." set 7:30; it now sets 6:30. "Sorry", "wait", "I mean", "actually",
  "make it" and "make that" do the same. The am or pm said first holds when the
  second time has none, and "five forty p.m., no, a.m." changes only that.
- **A reply that does not settle on one time sets nothing.** "Six thirty a.m.,
  seven thirty a.m." set 6:37, "change it from six to seven" 6:54, and "not six
  thirty, seven" 6:37. The call now asks again, as it does after a correction
  that could be the minutes ("six fifteen, no, thirty") or says anything besides a
  time. Such a reply never cancels a wake-up.
- **An unread battery or Wi-Fi no longer reads as a good one.** Each is read by a
  request of its own after the login. When that request failed while an alert
  rested on it, the poll posted "Cordless recovered — back to normal" and the
  alert came again two polls later. The alert now holds until the reading is
  taken, also across a failed login, a restart, or the alert getting worse in
  between.
- **A failed cordless login says why.** Every failure was reported as a wrong
  `cordless_password` or a `cordless_cert_sha256` mismatch, a handset slow to
  answer included. The reason now says no usable reply, a refused login or a
  certificate mismatch, and the log gets a line when logins start failing.

## 0.130.1

**A room number said with a pause in it connects, a temperature or a percentage
no longer rings a room, and a failed login no longer turns a lapsed cordless
alert into a recovery.**

- **A pause inside a spoken extension no longer re-prompts.** On 0.130.0 a tens
  word never took its unit across punctuation, so a caller who hesitated
  ("Seventy... six.", "Seventy, uh, seven.", "Seventy. Six.") reached no room,
  and the operator or 411 asked again. The number is still read that way first.
  When that finds no room, and no room is clearly named, it is read again with
  the pauses ignored: those three now reach `76`, `77` and `76`. "Seventy. Seven
  one." is still `71`, "Eighty... one." still `80`, and "Seventy... one moment."
  still asks again. A feature word at the operator, or a cancel or list word at
  411, still comes before a number with a pause in it.
- **An "oh" before the number is ignored.** "Oh, seven one." was read as the
  digits 0, 7, 1 and re-prompted; it now connects `71`. "Eight oh" is still `80`.
- **A number said right before a unit no longer rings a room.** At the operator
  and at 411, "seventy-two degrees", "75%" or "eleven o'clock" is not taken as an
  extension, and the rest of the reply connects only when it clearly names a room
  or an extension.
- **A failed login no longer turns a lapsed call-quality alert into a
  recovery.** The clear of a cordless alert was judged by the reasons of the last
  unhealthy poll, so one poll that could not log in just before a poor call left
  the 15-minute window was enough to post "Cordless recovered — back to normal."
  with no call measured since. A poll on which the handset answers but the login
  fails no longer replaces the poor call, so the clear reads "alert lapsed".
  0.130.0 corrected the slow-poll form of this.
- **Documentation.** The cordless page said a dial plan changed on the handset
  after it matched shows within the hour. It can take an hour plus one poll. The
  voice-operator page says when a spoken number is not an extension.

## 0.130.0

**Rooms and feature codes can ring on their last digit: the add-on prints the
dial plan the gateway and the cordless need, and the reference numbering has no
number that begins a longer one.**

- **Why every number waited.** A Grandstream device (the GXW gateway, the WP826
  cordless) sends the dialled digits as soon as they fully match a dial-plan
  entry that no other entry could still extend. A number that could still grow
  waits for the No Key Entry Timeout (4 s by default) or `#`, which a rotary
  phone cannot dial. Both reference devices were running Grandstream's factory
  plan, `{ x+ | \+x+ | *x+ | *xx*x+ }`, whose `x+` can always take another
  digit, so every number waited for the timer. A dial plan and a 3-second
  timeout written from the gateway's SSH shell were not in effect.
- **The add-on prints the plan its numbering needs.** At start it logs a
  `device dial plan` line for the gateway (Profile 1 Dial Plan, `P4200`) and
  the cordless (Account 1 Dial Plan, `P290`), and writes the same plan to
  `/run/switchboard/device-dialplan.txt`. The plan lists exactly what the
  dialplan answers: `0`, every room, every feature code in use, `911` and
  `933`, and with the trunk on the outside numbers. In direct-dial mode one
  more entry, a 10-digit number beginning with a digit nothing else uses, lets
  a number dialled without the `1` still reach the "needs a one in front"
  prompt. A WARNING names every room or code that waits because a longer
  number begins with it, and a plan longer than the 1,024 characters the
  cordless's setting holds. A change to the rooms, the codes or the trunk
  changes the plan. The Asterisk dialplan generated for
  the same options is unchanged apart from comments.
- **The cordless check compares its dial plan.** While that file holds a
  plan, the device-health monitor reads the handset's `P290` first on a poll's
  own login and compares it with the plan, ignoring whitespace.
  `sensor.switchboard_cordless_health` gains a `dial_plan` attribute:
  `matches`, `differs` or `unknown`. The first `differs` logs one
  WARNING, logged again only after a `matches`. It never changes the health
  level and raises no alert.
- **A cordless call-quality alert that only aged out says so.** A poor-call
  alert that cleared because its call left the 15-minute window could be
  posted as "Cordless recovered — back to normal." instead of "alert lapsed"
  when a request to the handset or the Home Assistant publish on that poll was
  slow. The monitor now tells one call from the next by the handset's own end
  time for the call, so the same call is never taken for a newer one.
- **New reference numbering and defaults.** The reference home moves to numbers
  that nothing longer begins with: rooms `71`–`78` on the gateway,
  the cordless on `79`, a softphone on `80`, and the feature codes clock
  `31`, wake-up `32`, lights `33`, page `34`, status `35`, announce `36` and
  voice assistant `37` (still off by default). `0`, `411`, `911` and `933` are
  unchanged. The option defaults follow: `clock_ext` to `assistant_ext` are
  `31`–`37` (were `41`–`47`), `gateway_ports` is `71`–`78` (was `11`–`18`) and
  `cordless_ext` is `79` (was `19`). Values already stored in an install's
  options are kept, so an existing install keeps its numbers. Under the old
  numbering `41` (the start of `411`) and, with direct dial on, rooms `12`–`19`
  (the start of `1` + an area code) still wait, and the start log names them.
- **The operator and directory assistance understand spoken tens.**
  "Seventy-one", "seventy one", "seventyone" and "extension seventy two" reach
  rooms `71` and `72`, as "seven one" does, and "eighty" reaches `80`. A tens
  word followed by a unit is one number, never 70 then 1, when a space, a
  hyphen or a dash joins them. Across sentence or clause punctuation (`.` `,`
  `?` `!` `;` `:` or an ellipsis) a tens word never takes the unit, so
  "Seventy. Seven one." reaches `71` and "Eighty, eight-zero." `80`, as on
  0.129.0. Extensions of three to six digits said digit by digit ("one zero
  one") resolve too. Digits said one after another are read together wherever
  they fall: "Three, or seven one?" reaches `71`, where 0.129.0 joined the
  first two digits of the reply (`37`). A digit before a tens or teen word
  reads as one three-digit number when that number is a room ("one twenty"
  reaches `120`). A spoken number that is not a room still never routes. When
  two spoken numbers are both rooms, the first one said wins, even when a later
  one is repeated or said another way ("Eleven, eleven. Or twelve." connects
  `11`); the choice used to vary from run to run.
- **A number that is not a room re-prompts.** A reply made only of number
  words that names no room is no longer scored against the room names:
  "Seventy." used to reach a room named "Basement", "forty" one named "Foyer",
  and "twenty one" with a room `20` and no room `21` connected `20`. Such a
  reply now re-prompts. A room whose name or synonym holds every word said
  still connects ("two" for "Bedroom Two"), and a room name said with the
  number decides ("seventy kitchen" reaches the Kitchen).
- **The dashboard's wake-up hint names the configured code.** The empty
  wake-up list said "dial 42" whatever the options said. It now names the code
  the dialplan answers (`wakeup_code` in `/api/status`), and no code when
  wake-up calls are off or the code was refused at start.
- **Documentation.** The new numbering throughout; the gateway page explains why
  numbers wait and gives the reference-home and prefix-mode plans. It no longer calls the gateway's SSH shell
  authoritative: a `set` + `commit` there has been seen not to take effect, so
  settings are written in the web UI or the HTTP API and read back after a reboot.

## 0.129.0

**A wake-up can be cancelled when the phone line turns "cancel" into a
sound-alike, and a call that understood nothing says the wake-up is still set.**

- **A "cancel" that comes back as another word now cancels.** Telephone audio
  loses most of an "s", and the recogniser wrote "cancel" as "Campbell." and
  "Campful." on 2026-08-21 and as "Okay, I'm full." and "Campful." on
  2026-11-23, the second time with the prompt hint added after the first in
  place. Both times nothing matched and the wake-up being called off rang. When
  a wake-up is set, a reply shaped like "cancel" (the whole reply, at most two
  words besides fillers such as "okay") now cancels it, as the word does. With
  no wake-up set it counts as not understood. Times are read first, as before.
  Checked against 1,288 recordings of 28 synthetic voices sent through the same
  8 kHz channel and recogniser: 535 of 560 spoken cancels now cancel (516
  before), and none of the 728 spoken times and other replies becomes one.
- **A "don't" stops a cancel.** "I don't want to cancel" and "never mind, keep
  it" used to cancel. A "don't", "not", "keep" or "leave" anywhere in the reply
  now cancels nothing; the reply counts as not understood. An echo of the recogniser's own
  prompt, which read as a cancel or as 6:53 PM, now does nothing.
- **A call that understood nothing ends with the wake-up that is still set.**
  It used to end "No wake-up call was set", which was false whenever one was. It
  now plays the recording that opens the call, "You already have a wake-up
  call…", and the time.
- **Two kinds of reply no longer replace a wake-up with the wrong time.** A
  zero with no other number after it ("Oh.", or whisper's "Oh, oh, oh." on
  noise) was read as the hour 0 and set midnight. A length of time ("ten more
  minutes", "one second") was read as that hour. Both now count as not
  understood. "Oh seven hundred", "seven oh five", "zero zero thirty" and
  "ten past seven" read as before.
- **A recording with no speech in it is not transcribed.** When nothing rose
  above the silence threshold, whisper still answered something, and any
  answer could act on the wake-up. The attempt now counts as a miss.
- **Each wake-up recording leaves a line in the log** with its length and why
  it ended, never the words, as the operator's recordings already do.

## 0.128.0

**The web terminal listens on an IPv6 address; comments left behind by the
documentation pass are corrected.**

- **`console_web_bind` can be an IPv6 address** (`::1`, or `[::1]`). The
  terminal's server opened an IPv4 socket whatever the address, so an IPv6 bind
  failed before it listened and the service restarted over and over, while the
  start-up log said it had started. It now opens an IPv6 socket for an IPv6
  address, and the log writes it as `[::1]:8100`. A bind that fails for any
  reason logs one line naming the address and the reason. A value that is blank
  inside its brackets (`[]`) means `127.0.0.1`, as a blank value does, in the
  start-up log as well as in the server. IPv4
  binds, the default included, behave as before.
- Failed logins to the web terminal and the SSH console are still limited to
  5 per address in 5 minutes, and an IPv6 network (`/64`) now also has a
  ceiling of 30 in that time, since one host can pick a fresh address in it for
  every try. Only attempts their own address was allowed count toward it, and
  a correct password takes its attempt back, so a device on the same LAN
  retrying a stale password locks out only itself, and devices signing in
  never use the ceiling up. An
  IPv4 client reached through a dual-stack `::` bind counts as its IPv4
  address. IPv4 clients are counted as before.
- Code comments, test notes, the operator-console reference and two changelog
  archive entries that still repeated claims the 0.127.0 documentation pass
  corrected now match the code: the console's footer order, what a mistyped
  resize message would have done, the outside line not being the emergency path,
  the cordless battery rule, how announce and wake-up delivery records are named
  and joined, and whose telephone numbers the call-quality ledger held.
  PERFORMANCE.md no longer calls the 2026-09-01 outage the only one the system
  has had.
- `tools/wp826.mjs login` (not part of the add-on image) no longer prints the
  start of the session id.

## 0.127.0

**The documentation, checked against the code.**

- Every Markdown file was compared with the code it describes. 238 statements
  that were wrong, out of date or incomplete are corrected, each re-checked
  against this release's code first: in the README, DOCS.md, SECURITY.md,
  PERFORMANCE.md, the reference pages, the option help text, the changelog
  archive, and code comments that repeated a corrected claim. 18 of them are
  places where one page still disagreed with another after its own fix, among
  them the wake-up scene's help text, which said the scene fires when the call
  rings: it fires when the call is answered.
- Old release notes stay the record of their release: an entry was corrected
  only where it misdescribed that release when it was written, never to
  describe what later releases changed.
- Example values that looked real now use reserved forms (`sip.example.com`,
  555-01xx numbers).
- The device-health monitor's start-up note about an unset
  `cordless_cert_sha256` names the section with the pinning steps, instead of a
  numbered section that no longer exists, and says what an impostor would
  capture: the salted login hash, from which the password can be recovered
  offline (the password itself is never sent).
- Nothing else changes: calls, prompts and every option behave as in 0.126.0.

## 0.126.0

**What a caller said no longer reaches the add-on's log when a spoken reply fails.**

- The phone-to-speaker announce confirms with "Announcing on the speakers:"
  followed by the words it heard. When that reply could not be rendered, the
  line logged for the failure quoted the start of its text, and a render that
  timed out logged all of it, so the caller's words reached the add-on's log
  (the Log tab) whatever `assistant_transcripts` said.
- The line logged when a reply cannot be rendered, for dial-a-status, the
  directory, the announce and the wake-up readout, now follows the rule the
  speech recognizer and the voice assistant already follow: it quotes the reply
  only while `assistant_transcripts` is on, and otherwise gives its length and,
  for a render that failed with an error, only the kind of error. If the
  setting cannot be read, the reply is left out. The wake-up readout's own note
  that it skipped the weather or a calendar entry still names what it skipped.
- Calls sound the same; only the log line of a failed reply differs.

## 0.125.0

**Fixes found by a documentation review.**

- **Lights menu (`43`): rooms and lights that could not be chosen by name now
  can be.** Lights with no area are read out as "Unassigned", but saying it
  ended the call, because that area's internal name was also the menu's signal
  for "cancel". A room or light whose name holds or sounds like a command word
  ("Top Floor" is close to "stop"; "Exit Sign", "All Lights") could not be
  chosen either, because the command words were checked first. Saying a whole
  name now chooses it; a command word on its own still cancels or lists, unless
  something is named exactly that word. An area actually named "Unassigned" now
  takes the lights with no area (except one named like a light already in it),
  instead of standing beside a second "Unassigned" that could not be told apart. The
  goodbyes also say what happened: a cancel at the light step was answered as
  a mishearing, and two mishearings at the on/off step as a cancel.
- **The standalone web terminal (`:8100`) starts only with a login.** With
  `console_users` empty it used to run on `127.0.0.1:8100` with no login. Under
  host networking that address is the host's own, so every program on the host
  and every other host-network add-on could drive the operator console through
  it. It now stays off until `console_users` has a valid entry, and the start-up
  log says why. The operator console in the add-on's panel in Home Assistant is
  not affected; it is signed in by Home Assistant.
- **`tools/wp826.mjs` checks the handset's certificate on every connection.**
  With `WP826_CERT_SHA256` set, it compared the pin once on a separate
  connection, then sent the login, password included, on new connections it
  did not check. Each request now runs on a connection whose certificate was
  checked first, and a mismatch stops the command before that request is sent,
  naming it. Its `fingerprint` command, the documented way to get the pin, no
  longer needs a password file, and `WP826_PORT` sets a port other than 443 (a
  value that is not a port number is refused). The tool is not part of the
  add-on image.
