# Changelog archive

Earlier Switchboard releases, newest first. The most recent ones are in
[CHANGELOG.md](CHANGELOG.md).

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

## 0.124.0

**No feature code or room can take the place of the emergency notice.**

- `911` and `933` are always answered with the spoken notice that emergency
  calls cannot be made from these phones, and with a trunk in prefix mode so
  are the prefix followed by either (`9911` and `9933` by default). The check
  that skips a feature code colliding with a room or another code did not
  include them: a feature code set to `911` or `933` was written into the
  dialplan ahead of the notice and answered those calls in its place, and the
  start-up check said nothing about it. Now any of the eight feature codes set
  to one of these numbers is skipped at start, with a log line saying it is an
  emergency number, and the notice keeps the number.
- A room numbered `911`, `933`, or a prefixed form while the trunk is on, gets
  a WARNING at start. Dialling its number from a phone plays the notice, because
  the notice's extension outranks the room pattern, while the operator,
  directory assistance, transfers, paging and inbound calls still reach it.
  The room is kept, so its phone still registers and places calls. A prefixed
  form is an ordinary number while the trunk is off, since nothing answers it
  then.
- Configurations that use none of these numbers produce the same dialplan as
  before.

## 0.123.0

**A spoken reply no longer stays behind in the add-on after a hang-up.**

- Every reply a voice feature speaks on a call (the directory, home
  automation, dial-a-status, the phone-to-speaker announce, the wake-up
  readout and the voice assistant) is rendered to a WAV in the add-on's
  `/tmp` and deleted once it has played. A call that hung up while a reply
  was being rendered or played skipped that deletion, and the WAV stayed until
  the add-on next restarted: about 16 KB per second of speech, and a reply
  can repeat what the caller said: the announce line's read-back always does,
  and an assistant reply can. The web UI's once-a-minute housekeeping now
  removes such a file 10 to 11 minutes after it was written.
  It takes only regular files with the names the voice scripts give them,
  never a link or a directory, and leaves every other file in `/tmp` alone.

## 0.122.0

**Spoken replies on a call are shaped for the phone band too.**

- Everything the voice features say that has no recording is spoken by
  espeak-ng through `switchboard-tts`: the directory (`411`), the lights menu
  (`43`), dial-a-status (`45`), the announce line's prompts and read-back
  (`46`), the wake-up weather and calendar, and the voice assistant (`47`).
  That speech now goes through the handset announcements' mastering (0.121.0),
  by the same code: the ffmpeg chain to the 300–3400 Hz band with the
  consonants lifted and ffmpeg's resampler to 8 kHz, then the speech level set
  to the built-in prompts' -15 dBFS under a -1 dBFS peak limit. espeak-ng's own
  output measures -18.6 dBFS, so the replies are about 3.5 dB louder, level with
  the prompts around them. On a Home Assistant host a 2-second reply renders in
  about 0.20 s instead of 0.06 s, and a 9-second one in 0.28 s instead of
  0.08 s.
- If ffmpeg is missing, fails, runs past 3 seconds or returns unusable audio,
  the reply is spoken exactly as in 0.121.0, and the Log tab says so once per
  start, without the words. The limit is 3 seconds, not the announcements' 10,
  because the callers allow a reply's synthesis 20 seconds (the assistant 25)
  and espeak-ng alone may take 15. After a run past it the shaping is skipped
  for 10 minutes, so a stalled ffmpeg delays one reply, not every reply after
  it. Silence, replies under 20 ms and speech of 120 seconds or more are spoken
  unshaped and not logged.
- `switchboard-tts` now writes its own lines straight to the Log tab, so one
  is not lost when the caller hangs up while a reply is being made. The
  directory, dial-a-status, announce and wake-up features used to drop them; the
  lights menu and the assistant, which carried them on their own `tts failed`
  line, now show them on the line before it. They never contain the words.

## 0.121.0

**Announcements to the handsets are shaped for the phone band.**

- Every phone here hears 8 kHz narrowband audio, about 300–3400 Hz. The speech
  of a handset announcement (`POST /api/announce/<ext>`, `{text}` or `{url}`)
  now goes through one ffmpeg process: a 250 Hz high-pass, -2 dB at 500 Hz,
  +5 dB at 2.8 kHz for the consonants, a 3.5 kHz low-pass, 3:1 compression,
  and ffmpeg's resampler to 8 kHz, which keeps energy above 4 kHz from folding
  back into the band as hiss (the old resampler left a 6 kHz tone only about
  15 dB down at 2 kHz). Each clip's speech is then raised toward the
  built-in prompts' level, -15 dBFS, by at most 20 dB, under a look-ahead
  peak limiter at -1 dBFS. Speech up to about 15 dB quieter than typical TTS
  output reaches that level; a quieter clip gets the full 20 dB and stays
  below it. The chime is not processed and sits about 3 dB above
  the speech.
- If ffmpeg is missing, fails, runs past 10 seconds or returns unusable audio,
  the clip is rendered exactly as in 0.120.0, and the Log tab says so once per
  start. After a run past 10 seconds the shaping is skipped for 10 minutes, so
  a stalled ffmpeg holds back one announcement, not every one after it. Silence
  and clips under 20 ms are not shaped and not logged. The same input renders
  the same bytes, so duplicate suppression is unaffected. On a Home
  Assistant host, a 10-second `{text}` or WAV clip renders in about 0.2 s
  instead of 0.4 s, as the Python resampler is off its path, and a 10-second
  MP3 clip takes about 90 ms longer. Announcements to the Home Assistant
  speakers (`46`) are unchanged.
- A WAV `{url}` clip cut off mid-sample now plays up to the cut instead of
  failing with HTTP 502. A WAV whose chunks the reader cannot follow, or with
  no frame rate, no longer raises an error; it is handed to ffmpeg, which
  usually cannot decode it either, so it still fails with HTTP 502.

## 0.120.0

**Recorded prompts can be replaced with your own recordings.**

- A file in `/app_configs/<slug>/prompts` (`addon_configs` on older Home
  Assistant releases) named after a prompt (`sw-greeting.wav`,
  `sw-no-emergency.ulaw`, ...) replaces the built-in recording at the next
  start: an 8 kHz mono 16-bit PCM `.wav`, raw µ-law `.ulaw`, or both. A `.wav`
  given alone gets a µ-law copy, the phones' codec; given both, the phones play
  the `.ulaw`, and the summary line counts those names. Removing the file and
  restarting returns the built-in prompt. DOCS.md lists every prompt and what it
  says, with conversion commands.
- Each file is checked first: a built-in prompt's name, a regular file and not
  a link, 0.1 s to 1 MiB, some sound above about -50 dBFS, for a `.wav` the
  format above, and for a `.ulaw` not a WAV, MP3, FLAC, Ogg, AIFF, Sun/NeXT,
  CAF or MP4 file renamed. A file that fails is skipped with one log line, and
  that prompt keeps its built-in recording, the `911` notice included. Raw
  16-bit PCM or A-law named `.ulaw` cannot be told from µ-law and plays as
  noise; DOCS.md says how to make the file and to dial `933` to hear the
  notice. Anything unexpected in this step leaves every prompt built-in and the
  start carries on. One line sums up the start.
- The shipped recordings stay write-locked. The accepted files are installed
  under `/run/switchboard/prompts` and played from there by absolute path, so
  a custom `.wav` can never lose to the built-in `.ulaw` beside it. The
  dialplan, every voice flow, the test ring and the talking clock ask one
  resolver which recording a prompt plays; the clock measures that same file,
  so its tone stays on the second it names.

## 0.119.4

**The dashboard no longer shows the trunk provider's server.**

- The header and the Trunk position typed the host set in
  `trunk.provider_host`, and `/api/status` sent it to the browser, where the
  developer tools could read it whatever the page drew. A provider's host is
  usually a regional point of presence, so it can say roughly where the house
  is. The status now carries only whether the trunk is on and its
  registration; the header reads `trunk: on` and the Trunk position `on`,
  beside the registration as before.
- The operator console showed only the registration and is unchanged. The
  add-on's Log tab still names the host on a trunk registration retry.

## 0.119.3

**The readable Asterisk log no longer names the trunk provider's server.**

- `/share/switchboard/asterisk.log` kept the provider's host on every trunk
  registration retry, on the reasoning that it identified nobody. A provider's
  host is usually a regional point of presence, so it can say roughly where the
  house is. Both scrub passes now take out every whole-host occurrence, on any
  line, of the host name set in `trunk.provider_host` or `trunk.from_domain`
  (in the options or the options overlay, with or without a `sip:` scheme, a
  port or a trailing dot), and the host name in each `sip:` URI on a
  registration line, configured or not. An address set there is not a host
  name: a private one is masked as before, a public one stays. The boot pass
  writes `<trunk-host>`, the per-poll pass a mask of the same length; the port,
  the masked account and the retry interval stay.
- The boot pass scans the whole file at every start, so the lines already there
  go at the first start of this version: on a copy shaped like an affected log,
  130 retry lines naming the host 260 times, it left none and changed no other
  line. Backups taken before that start, the private `/data/state/asterisk.log`
  and the add-on's Log tab still carry the host.

## 0.119.2

**No root read or write in `/data/state` follows a link.**

- `/data/state` belongs to the `asterisk` user, its group can write it, and it
  is not sticky, so that user can put any name in it. Five root writers there
  still went through a name: the ever-registered set wrote a fixed
  `<file>.tmp`; the low-MOS capture appended, trimmed and changed its mode by
  name; the link-health ledger read the old file by name, which copied a link's
  target into a ledger the `asterisk` group reads, and set its mode by name
  after the replace; the wake-up and MWI stores opened and changed the mode of
  their `.lock` files by name, and read the store by name before rewriting it.
  Each now reads and appends through a no-follow descriptor on a regular file.
  A writer that replaces its file writes a new temporary file of its own, with
  its mode settled before the replace.
- A link or a FIFO at a store's lock name is removed and the lock created
  again, so wake-ups keep ringing; a directory there refuses the call. A FIFO at
  a store's name reads as an empty store instead of hanging the reader.
- Root reads from `/data/state` follow no link either, and none blocks on a
  FIFO: the two alert latches, the ever-registered set, the call ledger
  devhealth reads every cycle, the durable Asterisk log rtpmon reads for
  transitions, and the backup hook, which opens every file there and in
  `/share/switchboard` to flush it. A FIFO at a latch, the set or the call
  ledger stopped its poller, at start or on its next cycle. One swapped in after
  a check by name stopped rtpmon at the log, and hung the backup hook and the
  backup it runs in.
- The latches and the set are read up to 64 KiB and the log up to 512 KiB a
  cycle, so none of them is read whole, whatever its size. A set nested too
  deep to parse, or one whose `exts` is not a list, no longer stops rtpmon at
  start.
- rtpmon now saves `ever-registered.json` as `0600`: it is the file's only
  reader. A set saved before keeps its mode until an extension registers for the
  first time. The low-MOS capture goes back to root on its next write; on
  installs that ran v0.102.0 to v0.108.x it was owned by `asterisk`.
## 0.119.1

**The gateway alert needs two link-health samples, not two of its own cycles.**

- Gateway health is read every 120 s off a rollup published every 300 s, so
  a GXW reboot caught by one sample (a firmware auto-install at 01:00, the
  weekly reboot) was read twice and raised "all 8 gateway ports down", then
  its recovery. The alert now advances only on a sample with a new
  `measured_at`, as the cordless's registration does, and goes out on the
  first read of the second; a recovery comes on the first new sample that
  reads `ok`. A rollup without `measured_at` is judged cycle by cycle.
- No reading inside the 360 s startup grace counts. Its "re-registers"
  reading is still published but no longer raised as a card, and a gateway
  already down at start alerts 480 to 720 s after the start (was 480 s).
- The cause is decided a sample later. In 3,000 simulated outages the gateway
  and outage alerts named the same cause in all; before, they differed in
  198, each a cordless dropping one sample after the ports.
- Gateway and cordless alerts survive an add-on restart. Each is kept in
  `/data/state` with whether its card was shown and the host boot; a shown
  alert is not raised again, and its recovery still comes (a gateway already
  back clears on the first sample read after the grace, 360 s after the
  start). One not shown, raised over 7 days earlier, or raised before a host
  reboot, which clears Home Assistant's cards, is raised again if the
  condition persists.
- The fleet-outage alert is not restored after a host reboot either. Its
  latch now carries the host boot, so an outage still on is announced again,
  card and push, on the second settled sample, and one already over posts no
  recovery.
## 0.119.0

**A phone-system outage reaches the phone, and its alerts name what is down.**

- On 2026-11-12 the host moved to a new address at 18:28 MST (01:28 UTC on
  11-13) and all nine phones were unregistered from 18:31. Every alert was a
  silent notification card. The outage card counted "10 of 10", including
  ext 20, which has never registered; the gateway alert said the GXW had
  likely lost power; cordless health read `ok` throughout; and both
  link-health rollups read `unknown`.
- The fleet-outage alert and its recovery are also pushed to
  `wakeup_push_target` ("phones down", "phones back"): ordinary pushes, not
  critical ones, and not retried. The key is unchanged; its label is now
  "Phone Push Target". `link_health_alerts: false` silences the push too.
- The outage alert clears only once two fewer phones than its threshold are
  down (3 of 9) on two consecutive samples, and the recovery names any still
  down ("still down: ext 14"). It cleared on the first sample under the
  threshold, so four ports dead and a fifth re-registering every 15 minutes
  raised and cleared it four times in 100 minutes.
- The outage latch is kept in `/data/state`, with whether the alert was
  shown. A refused card counts as shown once its retry posts it. A restart
  during an outage does not raise or push a shown alert again, and its
  recovery still comes; one muted or lost unshown is raised after the
  restart.
- Extensions that have never registered no longer count toward the outage
  threshold or appear in its text ("9 of 9"). `link_health` gains `expected`
  and `never_registered_exts` attributes.
- Cordless health reads the cordless's SIP registration off the link-health
  rollup: unregistered on two consecutive rollup samples read after the 360 s
  startup grace is `critical`, even with no IP to probe. A reboot inside one
  sample, or a rollup that cannot say, raises no registration alert; the LAN
  probe can still report a rebooting handset unreachable. The sensor gains
  `sip_registered`. A cleared registration, reachability, battery or Wi-Fi
  alert now reads as a recovery, not "alert lapsed". No cordless alert clears
  while the newest sample shows the handset unregistered, and with nothing to
  probe, such a cycle does not publish `ok` over the alert.
- When every gateway port and the cordless drop together, the outage,
  mass-drop and gateway alerts name the Switchboard host or the network
  rather than the gateway. A port still up, a cordless already down before
  the outage began (even one sample before), or a drop healed before the next
  sample keeps the gateway wording.
- `link_health` reads `unavailable` when no phone that should be up is
  reachable, and `wired_link_health` when no gateway port is; `unknown` now
  means only reachable but not yet measured. Units and `state_class` do not
  change.
- A failed push no longer names its target in the add-on log.
## 0.118.0

**The "phones dropped" card says only what is true of each phone it names.**

- The link-health monitor also catches a fleet that drops between two samples,
  from Asterisk's log. Its card said the phones "came back before the next
  health check" and were "up now, not a current outage" whenever enough phones
  had gone Unreachable since the last sample, without looking at the sample it
  was judged on. Twice that sample showed them down: 2026-11-02 01:01 MST
  (08:01 UTC), the gateway's weekly reboot caught mid-reboot (8 wired ports
  down), and 2026-11-07 19:06 MST (02:06 UTC on 11-08), a router reboot (all 9
  phones down). Both fleets were back by the next sample.
- The card is now judged per phone against the sample. A "dropped briefly ...
  up now" card is posted only when every phone that dropped is reachable in
  it. Otherwise a "phones dropped" card is posted at once, naming the phones
  still unreachable at that check, and a later check replaces it under the
  same id: who was back, and who, if anyone, still was not. "Not a current
  outage" is said only once every one of them is back and the sample is not a
  fleet outage. Phones re-register one at a time, so a sample can show one to
  three still down while the fleet is below the outage threshold; judged per
  fleet, that read as healed.
- "All phones" and "nothing was reachable" are said only when every
  registered phone dropped. The threshold is half the fleet, and a phone that
  stayed up (often the cordless, which the outside line rings) kept working.
- If the phones stay down, the outage alert ("phones unreachable") follows as
  before and the card says so when the outage threshold is met. A second drop
  while a card is open gets a card of its own; each is updated under its own
  id.
- Asterisk's log is now read just before each sample rather than after it, so
  every drop counted was logged before the sample that judges it.
## 0.117.0

**An alert Home Assistant could not accept is posted once it answers.**

- The link-health and device-health monitors raise each alert once, when a
  state changes: the cordless goes critical, the phones become unreachable, the
  outside line drops. When Home Assistant refused the notification, the alert
  was lost. On 2026-11-07 a host reboot left Home Assistant Core unanswered for
  twelve minutes while the add-on was already running, and three alerts
  (cordless critical, all phones dropped briefly, cordless recovered) were
  refused and never shown. The phones recovered inside that window; a phone
  that went down during it and stayed down would have raised no alert at all.
- A refused alert is now kept and posted at the start of each later cycle of
  the monitor that raised it (by default every 2 minutes for device health and
  every 5 for link health). It is dropped only if Home Assistant refuses a retry
  of it more than an hour after it was raised, so every alert gets at least one
  retry of its own whatever the poll interval. A late post says so, and gives
  the time it was written.
- A newer alert with the same `notification_id` replaces a kept one, as Home
  Assistant itself does, so a stale "critical" never lands after its
  "recovered". The message that replaces it names the alerts that were never
  shown: the first, how many came between, and the latest three. An alert that
  was dropped is still named by the next alert for the same device or line, for
  12 hours.
- The "wake-up not delivered" card, which is posted when the critical push
  cannot be sent, is retried the same way. The push itself is not: an alarm
  that failed should not sound an hour later. Call-quality cards are not
  retried, since each call's recorder runs once and exits; their
  `notify_status` still records `failed`. The missed-wake-up notification keeps
  the retry it has had since the 2026-10-04 power cut.
## 0.116.0

**Each call-quality score is judged against its own stream; loss alerts at
1.5 %; a conversation with an abnormal jitter peak alerts.**

- Asterisk names its two quality scores the opposite way round to its loss
  counters: `rxmes` scores the audio the PBX sends and `txmes` the audio it
  receives, while `rxploss` and `txploss` count the reverse. The filter that
  discards a collapsed score as a re-INVITE glitch paired them by name, so each
  score was checked against the other stream's loss. A wake-up on 2026-09-25 that
  lost 43.8 % of its audio on the way to the cordless scored 20 for that stream;
  the filter compared the 20 with the microphone's 0 % loss and dropped it. Each
  score is now checked against its own stream, and that wake-up's record would
  show the 20.
- A short call that loses a few dozen packets now alerts in either direction:
  the loss alert moves from 3 % to 1.5 %, where loss alone already takes a call
  below `good`. Asterisk's score could not be relied on to catch it. The score
  for the audio the PBX sends falls on the running total of lost packets (41
  lost early in a 38-second call take it from 88 to 28); the score for the
  audio it receives falls on the loss per 5-second report (the same burst leaves
  it near 81). Across the last 300 recorded legs this adds two notifications,
  both short calls from the cordless to set a wake-up.
- The cordless's own low call score degrades its health sensor only when the
  PBX's record agrees. That check read `mes_tx`, the PBX's score for the
  handset's microphone, and now reads `mes_rx`, the score for what the handset
  heard. Replayed on the 42 low scores captured since 2026-09-15, every verdict
  is unchanged.
- A conversation whose receive-jitter peak goes above 60 ms now raises a
  call-quality notification naming the peak. That covers answered room-to-room,
  outside, inbound and transferred calls, calls connected by the operator or
  directory, and pages. An operator or directory call counts only when its
  connecting Dial() reports `ANSWER`, since one that connected nothing spoke
  only to the speech recogniser. Each leg now records that value as
  `dialstatus` (ledger schema 7). The
  excellent/good/fair/poor grade is unchanged, as with a round-trip alert.
  Wake-ups, announcements and the voice menus are not checked: the figure
  measures the stream the PBX receives, which on those legs is a handset
  microphone nobody hears. There the WiFi cordless often peaks at 40–58 ms, 50
  times in 33 days with under 0.5 % loss. Across the last 300 recorded legs the
  check would have raised one notification.
- The filter that discards a collapsed score caused by a re-INVITE or transfer
  now reads the same receive-jitter peak, at the same 60 ms line. It used two
  single-moment readings before. One of those, the far end's last report, read
  as high as 136 ms on talking-clock and assistant legs whose received audio
  was steady, so a glitch on such a leg could stay in the score as a false
  "poor". No verdict in the current ledger changes.
- Asterisk 20.11.1's own score (MES) gives jitter almost no weight, because it
  multiplies the jitter in seconds. The README and the health-monitoring
  reference now say so.
## 0.115.0

**Documentation opens quickly in Home Assistant.** No change to how the add-on runs.

- Home Assistant renders the add-on's `DOCS.md` whole each time Documentation is
  opened, and it had grown to 137 KB. It is now a short operator guide (about
  25 KB): what to dial, everyday tasks, the options most often changed and the
  most common fixes, each linking to its full reference page.
- The full reference moved, unchanged in substance, to `docs/reference/` (sixteen
  pages and an index). README and SECURITY links point there, the Word and PDF
  manual is built from the guide plus every reference page, and tests keep the
  guide under 32 KiB and fail on any dead link or anchor.
## 0.114.2

**A way back from the console to the dashboard.**

- The dashboard's Console button replaced the page with the terminal, and nothing
  on the terminal led back. Its nameplate now carries a "← Dashboard" link when it
  is the dashboard's own console; the standalone terminal on its own port, which
  has no dashboard behind it, does not show one.
## 0.114.1

**The dashboard keeps the wake-up time you entered.**

- The dashboard rebuilds every line each 4 s, and held off only while a wake-up
  time box had focus. Safari moves focus off the box when Set is clicked, so a
  completed time could be wiped back to empty before the click landed, and Set
  answered "pick a time" without saving anything. A completed time is now kept
  for its line across rebuilds until Set or Cancel succeeds.
## 0.114.0

**The operator console is reached over SSH instead of telnet, and the board no
longer listens on the network at all.**

- **SSH on `console_port` (2300):** `ssh -p 2300 <user>@<ha-host>`, as a
  `console_users` entry. Password login only, with the web terminal's
  per-address lockout (counted separately); while `console_users` has no valid
  entry, every login is refused. Commands, sftp/scp and all forwarding are
  refused. The ed25519 host key is created on first start in `/data` (0600) and
  its fingerprint is logged at every start. No username, password or command
  line is logged.
- **The board listens only on a 0600 root Unix socket**,
  `/run/switchboard/console.sock`, which SSH, the web terminal and the sidebar
  console all connect to. It stops only when `console_enabled` and
  `console_web_enabled` are both `false`.
- **Upgrading:** telnet on 2300 is gone; that port now speaks SSH. An existing
  install keeps its saved `console_bind`, probably `127.0.0.1`, so set it to
  `0.0.0.0` for SSH from the LAN (the new default). SSH needs at least one
  `console_users` entry (now labelled "Console Users"). A blank
  `console_web_bind` now means `127.0.0.1`. `console_enabled: false` no longer
  turns off the web terminal. Sessions: SSH 16 connections (4 per address),
  web terminal 5, sidebar 5; the board's own cap rose from 5 to 32.
- Lines a stranger can cause on the SSH port (a failed or throttled login, the
  no-users warning) are written at most once per address per minute, with a
  count of those held back; a password that SSH's text preparation reduces to
  nothing is skipped, so it can never accept an empty password.
## 0.113.0

**A new look for the dashboard, the telnet console and the browser terminal: the
operator's position of a 1940s cord switchboard.** Nothing behaves differently.

- **Dashboard.** A walnut board with an engraved brass nameplate. Each line is a
  jack position: a lamp cap above a brass jack ring, beside a cream designation
  strip with the typed number, room name and state. Lamps are unlit for unknown,
  white for registered, amber for in use, flickering amber for ringing and red
  for offline, and every lamp also states its condition in words. On first paint
  the lamps warm up in turn; with reduced motion they appear lit. Buttons are
  typed words instead of emoji. The page keeps one theme whatever Home
  Assistant's light or dark setting is.
- **Telnet console.** A brass nameplate rule, lamp glyphs on each position
  (`◉` lit, `○` unlit, `✕` fault) with dotted leaders, amber for calls and
  ringing, in 256-colour ANSI. Every key binding and view is unchanged.
- **Browser terminal.** The terminal takes the same palette and typeface, with
  the page chrome as the brass nameplate.
- **Fonts are part of the add-on.** Federo (the nameplates) and Cutive Mono (the
  typed text), both under the SIL Open Font License, are served by the add-on
  itself: nothing is fetched from the internet, so the interface looks the same
  with the WAN down and makes no request that would reveal the household's
  address. Both web servers answer only the two file names, behind their
  existing guards.

## 0.112.0

**Phones may register only from the LAN, and registrations survive a restart.**

- **LAN-only room phones.** Every room endpoint now refuses a request from, or a
  contact at, an address outside the private ranges (`10.0.0.0/8`,
  `172.16.0.0/12`, `192.168.0.0/16`). A room secret, including the
  never-registered test extension's, is useless from outside even where the SIP
  port is reachable. The trunk has its own endpoint and is not affected.
- **Registrations are kept across updates and restarts.** Asterisk's internal
  database, which holds each phone's registered contact, moved from the container
  layer the Supervisor discards to `/data/state/astdb.sqlite3`. Restored contacts
  are qualified within 4 s of start-up (`max_initial_qualify_time`), so a phone
  still registered when the add-on stopped is reachable again within seconds
  instead of after its own next REGISTER (about a minute). The first start on
  this version begins with an empty database. The move is made in the image
  build: the boot pass's AppArmor profile may not write `asterisk.conf`.
## 0.111.0

**Fixes from a log review: log lines that say what actually happened, health sensors
that stay honest across a restart, and two web-UI hardenings.**

- **Web UI**
  - Refused requests on the web UI port are now logged with the client address, the
    method, the path and a reason (not from ingress, missing token, bad token, or
    LAN announce off), never the token, the headers or the query string. Only the
    first refusal per address and reason in each 10 minutes is logged in full; the
    rest are counted into one summary line (also written when the web UI stops), so
    these lines cannot use up the journal rate limit every container shares. The
    web server's own line for each refused WebSocket handshake or malformed request
    is unchanged and still written once per attempt.
  - The announce token is compared in constant time.
  - Speaker announcement clips are named from 64 random bits instead of the speaker
    script's process id and the clock, and are deleted five to six minutes after
    they are written. A once-a-minute sweep removes them even when no further
    announcement follows; handset clips are swept on the same schedule.
  - A test ring and an MWI change from the dashboard each leave a `web:` line in the
    log, including when the change was a no-op or Asterisk refused it.
- **Wake-ups and announcements**
  - `scene <id> fired for ext N` is logged only when Home Assistant accepted the
    call; otherwise the line says the scene was NOT fired. Before, `fired` was
    logged whatever the outcome.
  - `wakeup_retry_seconds` is raised to at least `wakeup_ring_seconds` plus one 20 s
    poll, with a WARNING naming both values at every start, and the start-up line
    shows the effective retry. With a ring within 20 s of the retry option's
    600 s maximum the clamp is expected, and the WARNING says so instead of asking
    for a value the form refuses.
  - While the handset is busy, the announcement-retry line says the replay is
    deferred because the handset is busy, instead of "is waiting for the handset".
  - The retry's `ActiveChannels` check stays. Asterisk 20.11.1 always reports that
    field blank; the upstream fix (first in 20.15.0) makes it a channel count, and
    the check already treats blank and `0` as idle.
- **Health monitors**
  - On a cycle where Asterisk's manager interface did not answer, `heartbeat.jsonl`
    wrote `wired_down: []`, which on every other row means no gateway port is down.
    It is now `null`, like `reachable`, and `down` is present and `null` too.
  - Gateway health no longer reports the previous run's reading after a restart. A
    link-health rollup measured before the device-health monitor started reads
    `unknown`, which never alerts, until a new one arrives, instead of `ok` with
    every port up while the ports were still re-registering. A real gateway alert
    straight after a restart can come one cycle later.
- **Logs and ledgers**
  - Each call-quality record now says what became of the
    `sensor.switchboard_last_call` update, as `sensor_status` (`posted`, `failed`
    or `skipped`) next to `notify_status`. The recorder runs detached with its
    output discarded, so a failed update used to leave no trace. Schema version 6.
  - The Home Assistant broker writes one traffic line an hour when there was
    traffic, counting requests by kind and outcome (`ok`, `http<code>`,
    `unreachable`, `refused`), and the partial interval when it stops. A broker or
    Home Assistant failure seen by the call-quality recorder never reached the log,
    contrary to a 0.110.0 note; the hourly line and `sensor_status` now cover it.
  - `switchboard-mwi` says when nothing changed (`MWI for 13 already clear ...`)
    instead of `cleared MWI for 13 (store + Asterisk)`.
  - The `rec` lines of the operator and of the status, directory and speaker-announce
    menus give the recording's length and
    how it ended (`bytes=... secs=... end=<reason>`), and end in `no-speech` when
    the phone sent nothing above the silence threshold, so "said nothing" can be
    told from "spoke briefly".
  - whisper-server's standard output is discarded. It was block-buffered, so its
    per-request lines reached the log hours late under one timestamp, were spliced
    into other lines, or were lost at stop. Its standard error and
    `switchboard-stt`'s own line per request are unchanged.
  - `backup-window.jsonl`, the one `/share/switchboard` ledger with no cap, is
    trimmed to its newest half once it passes 256 KiB.
- **Documentation and comments**
  - `backup-window.jsonl` brackets the Supervisor's copy of this add-on's own image
    and `/data`. When a backup includes `/share`, the Supervisor archives it after
    every add-on in that backup, with its writers still appending.
  - The telnet console and the web terminal listen on the host's loopback, which
    every host-network add-on and process shares.
  - With `log_level` `info` or more verbose, the add-on journal also records the
    host's LAN IPv4 address and its IPv6 address at every Asterisk start, and at
    every level the web UI's refused-request lines (the requester's address,
    method and path).
  - Heartbeat `transitions` are per poller process. Corrected comments on silent
    recordings (about 16 kB, 1.02 s), the low-MOS ledger (no comparison set is
    kept), the call-quality jitter fields and leg identity, and the durable log's
    growth.
## 0.110.1

**Changelog opens quickly in Home Assistant.** No change to how the add-on runs.

- Home Assistant renders the add-on's `CHANGELOG.md` whole each time Changelog is
  opened, and it had grown to 207 releases (319 KB). It now holds the ten most
  recent releases; everything older is in `CHANGELOG-ARCHIVE.md`, linked from the
  top of the changelog, which Home Assistant never loads.
- `scripts/rotate-changelog.py` moves the oldest releases to the archive, and
  `tests/test_changelog.py` fails when the changelog grows past 15 releases or
  48 KB, or when a release is missing, duplicated or out of order across the
  two files.
## 0.110.0

**The asterisk user no longer holds the Home Assistant token, and an input-validation
review of the dial plan closed seven gaps.**

- **The Supervisor token stays with the root services.**
  - The token grants the whole Home Assistant Core API.
  - Asterisk, its AGIs, the speech recognizer and every program the dial plan runs
    (the `asterisk` user) now start with `SUPERVISOR_TOKEN` and `HASSIO_TOKEN`
    removed from their environment.
  - s6-overlay keeps a copy of every container variable in
    `/run/s6/container_environment`, which shipped world-readable. It is made
    readable by root only at boot. Before this, any of those programs could read
    the token from it.
  - What they need from Home Assistant they ask a new root service for, the
    Home Assistant broker. It listens on a Unix socket (`/run/switchboard/ha.sock`,
    `0660 root:asterisk`) and forwards only the requests those programs make, each
    with its arguments checked: entity reads, the lights template, the home
    location, calendar reads, `light.turn_on`/`turn_off`, `scene.turn_on`,
    `media_player.play_media` of this add-on's own clip URL, the built-in local
    conversation agent, `sensor.switchboard_last_call` and a persistent
    notification. Everything else is refused and logged as `[ha-broker] refused`.
    Reads are trimmed to what the callers use, so no camera access token, picture
    URL or tracker coordinate is handed back, and a clip must be this add-on's own,
    on this host's web UI port.
  - The callers did not change: `ha_client` uses the broker by itself when it has
    no token. A broker that is down costs those features, never calls, and is
    logged as `[ha_client] Home Assistant unreachable through the broker`.
- **Dial-plan input validation:**
  - **The operator identifies a room by its PJSIP endpoint, never by caller ID.**
    The message-waiting clear used to put the caller's caller ID into the expression
    that gated it and into a shell command line. An outside caller transferred to
    the operator sets their own caller ID. `switchboard-mwi` also refuses anything
    but an extension.
  - **An outside caller transferred to the operator gets no house features.**
    Lights, the status readout, announcements, paging and the assistant are for
    room phones; connecting to a room, the directory, the clock and wake-ups stay
    open. The operator asks which room is calling again after its speech step (an
    attended transfer can change the caller meanwhile), and each feature asks
    again when it starts. A room's `*2` consult to `0` is not a room phone for
    this, and no longer clears that room's message-waiting indicator: dial `0`
    directly.
  - **Only digits, `*` and `#` reach the trunk `Dial`, and only digits reach a room
    `Dial`.** The outbound and room patterns match any character, and `Dial` reads
    `&`, `/`, `@` and `,` in its argument. A number the filter changes is refused.
    `+` is not allowed, which also closes a path around the `011` international
    block.
  - **The call-quality hook filters the channel name** before the shell sees it,
    as it already filtered the caller ID, stage and clip name.
  - **Spoken text can never be read as an option:** every place that starts
    `espeak-ng` passes `--` before the text and closes its stdin.
  - **Operator synonyms are scrubbed** of control characters, like room names, and
    must name a 2-6 digit extension.
  - **The weather forecast URL must be `https://api.weather.gov`,** checked where it
    is fetched, cached and read back from the cache.
- **The manual's typefaces are restored.** The 0.109.1 PDF, the first built on
  Ubuntu 26.04, came out with plain serif headings and proportional inline code:
  pandoc 3.7's template asks for Aptos (absent on Linux) and no longer bolds
  headings. The build now pins the template to Calibri and Cambria with bold
  headings, installs their metric-compatible clones (Carlito, Caladea) for the
  PDF, and maps code to DejaVu Sans Mono. The docs workflow checks each role
  before the build and the embedded faces after it, so a fallback fails the
  check instead of shipping.
- **CodeQL runs on Ubuntu 26.04**, like every other job; 24.04 is retired. Its
  published system requirements still list only 22.04 and 24.04, so the CI gate
  now refuses a Python analysis that reproduces none of the baseline's known,
  accepted findings (`check-sarif.mjs --min-accepted`): an analysis that extracted
  nothing can no longer pass as a clean one.
- **Tests:**
  - Every test file's standalone runner is one shared, discovering runner
    (`tests/_runner.py`). Hand-maintained lists and runner blocks defined above
    later tests had left 182 tests unrun by those entry points (counted by tracing
    each runner); CI's pytest run always ran them. `tests/test_standalone_runners.py` keeps it that way.
  - New: `test_ha_broker.py` (the broker accepts exactly what the programs send,
    generated by calling the real client functions), `test_tts_argv.py`, and tests
    for each dial-plan fix.
## 0.109.1

**Every build and check runs on Ubuntu 26.04.** No change to how the add-on runs.

- The tests, the AppArmor compile, the image builds, the documentation build and
  the release, tag and Dependabot workflows run on `ubuntu-26.04`. The aarch64
  image builds run natively on `ubuntu-26.04-arm`.
- Each job names its runner image instead of GitHub's floating `latest` label,
  which becomes 26.04 on 2026-10-19. The operating system a build runs on now
  changes only in a reviewed diff.
- CodeQL stays on `ubuntu-24.04`: its system requirements list only Ubuntu 22.04
  and 24.04.
- `tests/test_workflow_runners.py` pins every job's runner, including CodeQL's.
  SECURITY.md's CI supply-chain section describes the rule.
- This release's images are the first built on the new runners.
## 0.109.0

**The Asterisk Manager is split into two accounts, and the AppArmor profile's
second wave locks the Asterisk configuration, its spool and the s6 init trees.**

- **No Manager account can run a program.**
  - The single account held `originate` and `system`. With `system`, Asterisk lets
    an `Originate` run `System`, `Exec` or `AGI` and lets `Getvar` read `SHELL()`,
    so one secret could both place calls and run programs.
  - `switchboard-call` (`originate`, `call`) places, ends and transfers calls and
    reads device state and codecs. Asterisk refuses it `System`, `Exec`, `AGI`,
    `SHELL()` and `EVAL()`. Its credentials file is readable by root only.
  - `switchboard-status` (`system`) reads endpoints, contacts, channels and the
    trunk registration, re-registers the trunk and sets message-waiting. It
    cannot originate or run `Getvar`. Its credentials file is also readable by
    the `asterisk` group, for the message-waiting helper the dial plan runs.
  - Both secrets are also in `manager.conf`, which Asterisk must read, and
    `system` lets the status account read Asterisk's configuration. SECURITY.md
    lists what the split does and does not separate.
  - The dialplan functions that read configuration and the environment
    (`func_env`, `func_config`, `func_sorcery`) are no longer loaded. Nothing
    used them, and they let a call-class `Getvar` read configuration values.
  - Neither account holds `command` or `config`, and neither subscribes to
    events. Each account's access list now denies every address before it
    permits loopback; a lone `permit` was a no-op.
  - The secrets live in `/run/switchboard/ami-call.env` and `ami-status.env`, read
    on first use. The services no longer export a shared secret, and the old
    `ami.env` is removed at boot.
  - An action refused for want of a class is reported as an error, not as an
    empty board. Hang up and transfer accept only a real channel name, so
    Asterisk's `/regex/` form, leading blanks included, is refused.
- **The Asterisk configuration has one writer.**
  - `/etc/asterisk`, `/etc/localtime` and `/etc/timezone` are write-locked for every
    process, root included.
  - The configuration generator runs at boot under a nested child profile,
    `<slug>//switchboard_config`. The child lists exactly the files it writes and
    four capabilities, and it runs no program.
  - Only a root process that runs the generator by its path enters the child.
  - `/etc/asterisk` is now root-owned (group `asterisk`, read-only) in the image.
    The package had given it to the `asterisk` user, so Asterisk could rewrite
    its own dial plan.
  - The generator runs Python with `-I`, so environment variables cannot load
    other code into it.
- **Asterisk's spool and the s6 init trees are write-locked:**
  - `/var/spool/asterisk`;
  - `/command` and `/package`;
  - `/etc/s6-overlay` and s6's legacy `/etc` directories.

  The call-file loader `pbx_spool` is no longer loaded: nothing uses call files,
  and a dropped file could have placed a call.
- **The boot step no longer follows links in `/data/state`.** That directory is
  writable by the `asterisk` user. The root step that creates the shared stores,
  repairs their modes and owners and trims the durable log now acts only
  through a no-follow descriptor on a regular file. Before, a link planted there
  could redirect a root `chmod`, `chown` or truncation to any file.
- **Verified on the host's own AppArmor parser** with an isolated copy of the
  add-on.
  - Both accounts were probed action by action; every web-app Manager call and
    each feature code ran.
  - Message-waiting ran as the `asterisk` user, and the backup hooks, restarts,
    an options change and a stop/start all passed.
  - The audit journal held only the six deliberate write probes.
## 0.108.3

**Documentation audit.** No change to how the add-on runs.

- **The Asterisk Manager account is described accurately.** The README, the
  manual and SECURITY.md said the account has no shell-command privilege.
  - It withholds the CLI `command` class, but it holds `system`, which the
    trunk re-register needs.
  - With `system`, Asterisk lets an `Originate` run the `System` application,
    so whoever holds the secret can run a command as the `asterisk` user.
  - That is no more than Asterisk's own dialplan can already do, and the secret
    is readable only by root and the `asterisk` group.
- **SECURITY.md describes the CI supply chain:**
  - actions are pinned by commit SHA;
  - weekly grouped Dependabot version updates keep the pins current;
  - the auto-merge rules: CI passed on the exact commit, Dependabot's own pull
    request, workflow files only, no major-version change.
- **Missed wake-ups are described as they behave since 0.108.2.**
  - The ledger closes with a `missed` row.
  - A wake-up still rings if Switchboard is back within the 10-minute grace
    window.
  - The notification is retried until Home Assistant accepts it.
  - The README's wake-up summary covers misses too.
- **The gateway P-code table lists the Automatic Reboot codes**, including
  `P21931`, the day of the week a weekly schedule uses. The troubleshooting row
  explains a scheduled weekly reboot.
- **The README's install steps use Home Assistant's current menu names**
  (Settings → Apps → Install app), with the older add-on path for reference.
- **Smaller corrections:** a stale section reference; PERFORMANCE.md's test
  count (980); the cordless firmware note in the WP826 tool notes; a CI comment
  that renaming the CI workflow would switch off the Dependabot auto-merge.
## 0.108.2

**A wake-up missed while Switchboard was down is now recorded and reported.**
On 2026-10-04 a power cut took the host down from 01:46 to 08:15, and an 08:00
wake-up did not ring. When Switchboard started again it dropped the wake-up as
too late, which is right, but it left no record except one log line. Its single
notification attempt was made while Home Assistant was still starting, and went
nowhere.

- **The miss is recorded in the delivery ledger** as `missed`, with a `reason`:
  - `not-running`: the wake-up was due before Switchboard started;
  - `grace-expired`: the phone stayed busy or offline through its grace window.
- **The notification names the cause.** It no longer blames a busy phone for an
  outage.
- **The notification is retried every tick until Home Assistant accepts it,** for
  up to an hour (`WAKEUP_MISSED_NOTIFY_RETRY_SECONDS`).
## 0.108.1

**Documentation brought in line with the AppArmor review.** No change to how the
add-on runs.

- **The manual's troubleshooting table has a row for a profile refusal.** A feature
  that fails with `Permission denied` after an update leaves a `DENIED` record in
  the host's audit journal (`journalctl _TRANSPORT=audit`), not in the Log tab or
  `dmesg`. The row says how to find the record for this add-on and what its
  fields mean. It also notes that `apk add`, `pip install` and editing a shipped
  file in place now fail inside the container by design.
- **The restart-or-stall row describes the verified gateway behaviour.** With
  `P81` set, the gateway clears its registrations as it boots. So
  `Removed contact … due to request` and `Added contact` appear together, in the
  same second, at the end of the outage, and a power cut leaves them too.
- **SECURITY.md describes the profile exactly:**
  - no execute is ever refused, and no read outside `/root`, `/home` and the
    secret and kernel paths it lists;
  - what a write-lock refuses (writes, create, delete, rename, `mkdir`,
    truncation, hardlinks, `chmod`, `chown`);
  - that `/run` and `/tmp` are deliberately left unlocked;
  - how it was checked after deployment.
  The 0.108.0 notes said no read is ever refused, which was not true of those
  paths; that entry is corrected.
- **The profile's header gives the test procedure:** the CI job, the tests that
  pin the profile, and the isolated boot test under a test name that a release
  must pass.
- **The README and the manual's summaries mention** that Asterisk runs unprivileged
  and that the profile refuses unused capabilities and writes to shipped code.
- **Corrections:**
  - PERFORMANCE.md's test count is 979, not 960.
  - Asterisk's `Unable to install capabilities` start-up warning was confirmed
    gone after the 0.108.0 deploy.
## 0.108.0

**The AppArmor profile is narrowed.** It granted every capability, and every file,
signal and network access. It now removes what no process in the add-on uses:
- **Capabilities are an explicit list.** chown, dac_override, fowner, fsetid,
  kill, setgid, setuid and net_bind_service are allowed. Everything else is
  refused, including net_raw, which with host networking would allow sniffing
  on the LAN.
- **Shipped code is write-locked** for every process, root included: `/usr`,
  `/bin`, `/sbin`, `/lib`, `/init`, and Asterisk's AGI, sound and
  music-on-hold trees. A lock refuses writes, hardlinks, chmod and chown.
- **Explicit refusals:** reading `/etc/shadow`, writing kernel tunables,
  reading firmware and LSM state, mount, and tracing another process.

`file,`, `signal,` and `network,` stay broad, so no execute is ever refused,
and no read except of the secret and kernel paths above and of `/root` and
`/home`. s6-overlay re-reads `/init` when the container stops, and a per-path
list that misses one read crash-loops the container. Every new deny is audited
except the `/root` and `/home` ones, which are quiet: interactive `docker exec`
shells try to keep their history there.

The profile was compiled fresh with the host's own parser (AppArmor 3.1.7) and
loaded under a test name. An isolated copy of the add-on then ran under it, with
its own network and volumes, through:
- boot;
- one call to each feature code;
- the backup hooks;
- service restarts;
- a full stop and start.

The only denials recorded were the three deliberate write probes. On HAOS those
records go to the host's audit journal (`journalctl _TRANSPORT=audit`), not to
`dmesg`; the profile header and SECURITY.md now say so. A new CI job compiles
the profile on every change, and tests pin its shape.

**Asterisk starts as the `asterisk` user, with no permitted capabilities.** It
used to start as root and switch user itself (`-U`/`-G`). That kept root's
permitted capability set, because Asterisk asks to keep capabilities so that it
can hold on to net_admin, which the container never grants. A compromised
Asterisk — the process that talks to the SIP trunk — could then have raised
dac_override, setuid or chown again. It now starts through `s6-setuidgid`, as
whisper-server already did. Verified in the boot test: its permitted and effective
capability sets are both empty.

**Python bytecode is compiled into the image.** Nothing wrote `__pycache__` at
build time, so root services wrote it under `/usr` at runtime. The AGIs, running
as the asterisk user under root-owned code, could not write it, so they
recompiled every module on every call. `PYTHONDONTWRITEBYTECODE` is now set and
the bytecode is precompiled.

**The Asterisk start script no longer chowns its sounds and AGIs.** Only
`/var/lib/asterisk` itself (for astdb) and `keys/` are given back to the
asterisk user. A recursive chown walked the whole sound tree on every start, and
under the write-lock each file would be refused and logged.

**Corrections:**
- `/run` is not a tmpfs in this container. Several comments and SECURITY.md
  called it RAM-backed. The AMI secret and the announcement clips there sit in
  the container's own writable layer on disk, which the Supervisor discards
  when it recreates the container at every add-on start. They never go into
  `/data`, `/share`, `/config` or a backup.
- The gateway's command shell takes bare numbers: `get 4200`, not `get P4200`,
  which prints `(null)` whatever the value. The manual (§7.3) said otherwise.
- `.dockerignore` sat at the repository root, outside the `./switchboard` build
  context, so no build read it. It now lives in `switchboard/` and also
  excludes `.pytest_cache`.
## 0.107.0

**`log_level` now does what its documentation says.** The manual, SECURITY.md
and the option's help text all said that a `log_level` of `notice`, `warning`,
`error` or `critical` keeps Asterisk's verbose trace out of the add-on's Log tab.
That trace includes every dialled and calling number. It did not: Asterisk
always sends verbose lines to its console and drops there only the ones above
its `-v` count, and the add-on started it with `-vvv` at every level. Those four
levels now start Asterisk without `-v`. Asterisk still prints level-0 verbose
lines at any `-v`, so the add-on's own per-call `[rtpqos]` summary and
`Operator dial` lines move from level 0 to level 1: they leave the Log tab with
the trace at those four levels and stay in the durable log. A few of
Asterisk's own start-up and shutdown messages are level 0 and still appear.
`info` (the default), `debug` and `trace` are unchanged. The count is decided in one place, next to the logger
configuration, and handed to the start script through
`/run/switchboard/asterisk-verbosity`. Verified on Asterisk 20.11.1 with a
second, module-less instance: without `-v` its console printed none of the
verbosity-3 lines that its log file received.

**The durable log keeps its diagnostic lines at every `log_level`.**
`/data/state/asterisk.log` is now configured `verbose(3)` (it was `verbose(2)`).
In Asterisk 20.11.1 the number filters nothing that reaches the file. It sets
the level Asterisk produces verbose lines at, so the file keeps its
verbosity-3 lines — `Contact <n>/… is now Unreachable`, `Added contact` and
`Removed contact … due to request` — when the console runs without `-v`. The
documentation called the `Contact` line verbosity 2; it is verbosity 3.

**Asterisk's log lines carry the full date, milliseconds and UTC offset.**
`[Oct  1 01:00:17]` is now `[2026-10-01 01:00:17.289 -0700]`, in both log files
and on the notices, warnings and errors in the Log tab. A line can now be
placed against `heartbeat.jsonl` (UTC), the gateway's own log, and lines from
another year. The scrub of the readable copy and the outage reader key on the
message, not the date, and are tested with the new stamp.

**The manual explains how to tell a gateway restart from a network stall.** A
gateway that is back within its registration window renews most registrations
instead of re-creating them, so a restart can look like a short outage in which
most phones stayed registered. The troubleshooting table now says where to look:
the gateway's System Up Time, its Automatic Reboot schedule (`P21929`, `P21930`,
`P28118`), and `P81` (Unregister On Reboot). With `P81` set to `1`, a restart
leaves `Removed contact … due to request` in the durable log, which a stall
never does. `P81` is added to the gateway P-code table.
## 0.106.3

**With wake-up calls turned off, a repeated announcement is no longer held back
for a replay that cannot happen.**

The automatic announcement retry runs inside the wake-up scheduler, and that
service idles when wake-up calls are off. The web UI did not know that. If an
announcement never played, it still answered an identical repeat "duplicate,
already on its way", waiting for a replay that would never come, for up to about
three minutes. The web UI now reads the same switch the scheduler does, and with
wake-up calls off it treats the retry as off.

**The documentation was brought up to date with the code.** An audit of the
README, the manual (DOCS.md), PERFORMANCE.md, SECURITY.md and the configuration
help text found statements that had fallen behind recent releases, all now
corrected. Among them:
- The web UI port has three narrow LAN exceptions: speaker announcement clips,
  the cordless phonebook, and the token-gated announce API. It does not refuse
  every non-Supervisor connection.
- The talking clock code `41` waits for the dialling timeout, because it is also
  the start of directory assistance `411`.
- Call-quality alerts now cover wake-up, page and announcement calls too.
- The console bind defaults and what they affect.
- The announcement responses, retry limits and duplicate rules.
- Which services read and write the shared ledgers.
- Test counts, and several dates and version numbers.

**The release manual now shows the released interface.** The manual attached to
each release used to be built before that release's screenshots were rendered,
so it pictured the previous version's interface. The documentation build now
renders the screenshots itself before building the manual.
## 0.106.2

**The talking clock's tone now sounds on the second it announces.**

The clock read the time, spoke it, and only then sounded the tone. So the tone
marked the moment the readout **began**, as late as the readout was long: 4.5
to 8.6 seconds with the shipped recordings, and a different amount at every time
of day ("fifty-seven" takes longer to say than "ten").

It now works like a real speaking clock. It names a moment a few seconds ahead,
the first whole second that its own readout can finish before, worked out from
the lengths of the recordings it is about to play. It sounds the tone exactly on
that second. The tone always follows "…seconds" by the same short beat; any
extra wait, which is longest around the top of the hour, comes before the
numbers instead.

Each cycle writes one line to the add-on log with the second it named and how
far from it the tone started, e.g. `[clock] 16:15:52 tone +2 ms`. If the clock
code ever fails to run, the dialplan still plays the tone, so a caller never
hears silence where the tone should be.

## 0.106.1

**The Cancel button on a room card no longer runs off the card.**

A room card with a pending wake-up shows the clock, the time field, Set and
Cancel on one line. The time field is deliberately never squeezed, because a
native time field that is too narrow clips its AM/PM instead of scrolling. So on
a narrow card, or in a browser that draws a wider time field, the line was
wider than the card and Cancel was cut off at the edge. Cancel now always has a
full-width line of its own under the time and Set. At the dashboard's narrowest
card width, where even Set did not fit, Set now moves under the time field
instead of overflowing.

The dashboard pictures in the documentation now show a room card with its
pending wake-up and Cancel button. The script that renders them was copying the
page's source text instead of the page Python actually serves, so a time check
in the page never matched and no card ever showed a wake-up.

## 0.106.0

**The same announcement no longer plays twice in a row, and the dashboard no
longer stalls when no phone is registered.**

### Identical announcements are judged by what the room actually heard

An announcement was answered "duplicate" only by a record in the web UI's
memory, made when the web UI itself placed an identical call. That was wrong in
both directions:
- **Twice:** the same words reached a room twice when the first copy was an
  automatic replay (v0.105.0), went out while Asterisk could not report the
  phone's state, or played before an add-on restart.
- **Never:** "duplicate" was also answered after the room had since been asked
  for something different, or when the first copy never played at all.

The decision now comes from the delivery ledger whenever it can be read.
- **Already heard:** the same audio reached that phone within the last five
  minutes, with nothing different heard or still playing since. It is answered
  as a duplicate (`duplicate-suppressed`).
- **Still on its way:** the same audio is in flight, or waiting for the
  automatic retry to send it. The repeat is answered as a duplicate and
  recorded `duplicate-pending`; the copy already queued is the one the room
  hears, and it keeps its place in the retry rather than being displaced by
  each repeat. A repeat is held back only when something really will send it —
  with `announce_retry_attempts` at `0` nothing will, so repeats always go out.

"Door open, door closed, door open" is three announcements. An identical
announcement whose first copy can never play is sent at once. A stale, different
announcement waiting for the retry is not played after the room was told newer
content. The automatic retry uses the same ledger and retires a waiting replay
as `content-delivered` instead of saying it twice. The response to the caller is
unchanged: `{"ok": true, "skipped": "duplicate"}`.

Ledger rows name the content by a **keyed tag**, never by a plain hash of the
audio, because a plain hash in the shared folder would let anything reading it
confirm a guessed sentence. The key is created on first use and kept in the
add-on's private data folder. The phone announcement clips themselves are no
longer served to the LAN. Their names are in the shared ledger, so anything
that could read it could download what was said. Only the speaker
announcements that Home Assistant media players fetch are still served.

### No registered phone no longer means a 2.5-second status poll

When no phone is registered, Asterisk answers the contact list with an error
("No Contacts found") instead of an empty list, and sends nothing more. The
status read waited for an end-of-list marker that never came, so every
dashboard, console and link-monitor poll took its full 2.5-second timeout,
exactly when a whole-house outage made the dashboard most useful. The same
happened to the 4-second endpoint read when there are no endpoints at all (no
rooms and no trunk). An error
that is a request's first reply now ends that request, while an error in the
middle of a list still waits for the list to finish, as Asterisk requires.

- Every list read is now tagged and read the same way. The older reader, which
  stopped at the first "list complete" line of any kind, is removed.
- The add-on's AMI sessions now log in with `Events: off`. None of them reads
  unsolicited events, which only added bytes to every read.
- The trunk watchdog no longer reads "Asterisk could not answer" as "no trunk
  configured". In the seconds after a restart, before the registration module
  is up, that published the outside line as `unknown`.
- A registration kick that Asterisk refuses is no longer reported as sent.

## 0.105.2

**The handset check before an announcement now actually reads the handset.**

Before it places an announcement, the add-on asks Asterisk whether that phone is
in a call or has no contact at all. The answer came back empty on 28 of the last
29 announcements, so the check judged nothing: each one was recorded
`announce-guard-unjudged` and sent regardless. The fault was in how the add-on
reads Asterisk's replies. Asterisk writes this reply in two pieces a few
microseconds apart, and the reader stopped after the first piece — the one that
says "success" — before the piece carrying the answer arrived. It now waits for
the whole reply. The per-call codec on the dashboard is read the same way and
gets the same repair.

With the check working, **a refused announcement is now sent again**, like any
other whose audio never played (v0.105.0):

- `unreachable` — the phone has no contact, as the cordless does for the 30-45
  seconds after every add-on restart. The call is no longer placed into the
  void; the clip is replayed once the phone reports itself registered and idle
  twice in a row.
- `skipped-busy` — the phone is in a call or ringing. The clip is replayed once
  the line is free, rather than ringing through as call waiting.

The same limits apply: the `announce_retry_attempts` budget (two by default),
never started more than 150 seconds after the original send, and only the newest
announcement to a room. Both rows now carry the clip name, which is what lets
the retry find them. The response your automation receives is unchanged.

A refused announcement that is never replayed gets no `announce-undelivered`
verdict — it was never handed to Asterisk — and its history ends with the
retry's `announce-retry-skipped` row. Once it has been replayed it is judged
like any other announcement, so a replay that rings out unanswered still ends in
`announce-undelivered`.

## 0.105.1

**A wake-up can now be cancelled from the room card where you set it.**

The dashboard's only Cancel button lived in the "Wake-up calls" list further down
the page, below every room card and the active calls. The room card — where the
⏰ time box and Set button are — offered no way to undo what it had just set, so
from where you would naturally look there appeared to be no way to cancel a
wake-up at all. Each room card now shows a Cancel button beside Set whenever
that room has a wake-up pending, and it says "Cancelled ✓" when it worked.

Both Cancel buttons now also check the answer. The one in the list used to
refresh the page whatever happened, so a cancel the phone system refused looked
exactly like one that worked; it now says "Failed".

Also fixes the 0.105.0 entry below, which carried its heading twice.

## 0.105.0

### An announcement whose audio never played is sent again

For the third time in a fortnight, an announcement went to the cordless in the seconds after an add-on restart, before that handset had re-registered: Asterisk logged one error line, the phone never rang, nothing played, and the only record was a ledger row minutes later. The handset was back 38 seconds after the send that failed. v0.104.0 recorded that; this release **retries it**.

The retry runs in the same 20-second loop as the announce reconciler, and it will only send again once the phone **positively reports itself registered and idle, twice in a row**. Ringing, in a call, unregistered, or a state Asterisk could not report at all — all wait. A check that could not ask is what caused the original miss, and for a replay the safe answer to "we could not ask" is no.

**An announcement whose audio played is never replayed.** The confirming record carries the name of the clip, and a clip that has one is excluded permanently, at any age, in whichever order the records arrive.

It is the audio that decides, not the reason it was missing, so **an announcement nobody answers is retried too** — on a room phone with no auto-answer that means one message can ring the room up to three times inside two and a half minutes. The new **Announce Retry Attempts** option (`announce_retry_attempts`, default 2) is how you change that: set it to 1, or to 0 to switch the whole thing off.

Bounded at two attempts by default (`announce_retry_attempts` accepts 0 to 3), and **never started more than 150 seconds** after the original send — dinner being ready is not worth saying twenty minutes late. Two attempts a poll apart straddle the 30-45 seconds a cordless handset takes to come back after a restart. The 150 seconds is measured against how long a clip lives on disk (five minutes), not against the 120-second settling window: the phone is not even available until most of a minute into that window, and at 120 the second attempt could not happen at all for a handset that comes back slowly.

- **Never two calls at once to one phone.** Only the newest announcement queued to a room is replayed; an older one waiting for the same handset is retired as `ext-superseded` rather than rung in behind it. A second call to a handset that is mid-announcement cannot auto-answer — it would ring as call waiting — and the room would hear yesterday's message after today's.
- Each attempt is recorded as `announce-retry-attempted` with the clip, the attempt number and the handset state that cleared it. The row is written **before** the call is placed and the call is abandoned if it could not be written: an attempt that cannot be counted cannot be limited, and the count lives on disk so a restart cannot hand a clip a fresh budget.
- When the retry gives up it records `announce-retry-skipped` once, saying why: `too-old`, `budget-exhausted`, `ext-superseded` or `clip-gone`. Neither row is a verdict — `announce-undelivered` / `announce-unsettled` still land, now carrying how many retries there were.
- The undelivered deadline is now measured from the newest attempt, so a replay that is still ringing or playing is not reported as never delivered.
- A refused announcement no longer starts the duplicate-suppression window when the registration check **could not judge**. That night the window was armed by an announcement nobody heard, so an identical re-send would have been answered "duplicate" for audio that never existed.
- Clip storage and what a legal clip name is now live in one module shared by the web UI and the scheduler, and a replayed clip is re-validated against it: the right name for the right room, a real file inside the announce directory, never a link, and still short enough to play.
- A restart inside the retry window abandons the retry, deliberately: the clip lives under `/run`, in the container layer the Supervisor discards when it recreates the container at the restart, and a run that may not judge an announcement may certainly not replay one.

No new notifications. 68 new tests (802 → 870).

## 0.104.0

**An announcement that sounded terrible used to tell you nothing, and two
deliveries that went missing left no trace. All three are recorded now.**

Found in a review of the first day's logs from the four releases of 14-15
September.

**A bad-sounding announcement raised nothing.** When the phone system plays
something at a handset — a wake-up call, a page, an announcement — it has always
kept a full record of how that audio travelled, and it has always kept quiet
about it, on the reasoning that a clip cut short is not worth an alert. That
reasoning was sound, and it was guarding the wrong door: a clip cut short is
handled somewhere else entirely and never reached the rule. All the rule actually
silenced was a bad connection to the phone — the same connection the next real
conversation on it will use. Over the last fifty days it hid five of them. The
worst was an announcement on the evening of the 14th that played all the way
through, lost not a single packet, and was still arriving at the cordless
sounding like a bad mobile call, with round trips peaking near nine tenths of a
second. Nothing else in the house noticed, because the phone was reachable the
whole time. It just sounded bad. Those legs now raise a card like any other call,
which on the same fifty days works out at about three extra cards a month. A clip
genuinely cut short still stays quiet, and a wake-up call that did not go off
still wakes you about itself.

**An announcement nobody could check on.** On the evening of the 14th an
announcement went to the cordless 8.4 seconds after the add-on restarted, before
that handset had finished re-registering. It never played, and nothing told you:
the system has a check for exactly this — is the phone actually there? — but
that check asks Asterisk, Asterisk was not answering yet, and a check that
cannot get an answer lets the announcement through rather than risk silencing an
alert. That is still what it does, and deliberately so. What it does now as well
is write down that it could not tell. "The handset looked fine" and "nobody
could tell" used to look identical in the record; they no longer do. An
announcement the phone system refuses outright is also recorded properly now,
naming the clip it was about.

**A wake-up that quietly replaced another.** The next morning, a 06:20 wake-up was
replaced by a 04:00 one less than five minutes before the first was due, and the
record showed the 06:20 being set and then nothing at all — no ring, no cancel —
which is also exactly what a wake-up the system had lost would look like. A room
only ever holds one wake-up, so setting a second one quietly discards the first;
from now on that entry names the time that went away as well as the one that took
its place, whether it was set from a phone, the dashboard or the console.

**Two smaller things.** The call record now writes its timestamp in plain date
form alongside the raw number, because the two spellings across the shared folder
made one review report "no calls" for a stretch that held eighteen. And a
misdialled room number can no longer be mistaken for the call that judges how the
cordless sounded — three of those went in on the 15th, and a call that never
happened has nothing to say about one that did.

None of this rings anything, retries anything or sends anything new, apart from
the quality cards described above.

## 0.103.1

**Add-on updates will keep installing after Home Assistant retires an old build file.**

The v0.100.6 update logged a warning from Home Assistant: the add-on still named its base image in `build.yaml`, a file Home Assistant has deprecated. Since Supervisor 2026.04.0 the base image is passed to the build only while that file exists, so the release that stops reading it would have left the build with no base image. Every update would then have failed to build and simply stopped installing, while the old version kept running with nothing obvious to show for it.

The base image is now written in the add-on's Dockerfile, and `build.yaml` is gone. It is the same image as before — Home Assistant's Alpine 3.21 base — so nothing inside the add-on changes. The automatic test builds and the release build now read the same line your device builds from, and a new test fails if a second copy of the base image appears anywhere.

## 0.103.0

**Correction to 0.100.6.** That entry said the scrub "cannot lose a line the phone system is writing at the same moment". That was not true. The scrub checked once that the file had not grown, then rewrote it and cut it back to length. A line the phone system added after that check, but before the cut, was removed from the shared-folder copy. The private copy always kept it. No lost line was seen on the system where this was found, but the guarantee was wrong.

**The every-five-minutes scrub now never moves a byte.** While the phone system is running, the scrub covers each SIP account and home network address with a mask exactly as long as the original. It writes only over those characters and never shortens the file, so a line being written at the same moment cannot be lost.
- An account now reads `sip:` followed by one `*` per character.
- An address reads `<ip` followed by `*` up to its original length, so `192.168.1.71` becomes `<ip********>`.
- A stray verbose line keeps its timestamp and is starred out.

The scrub at add-on start runs before the phone system does. It still removes verbose lines, and it turns every mask into the fixed-length `sip:***@` and `<private-ip>`, so the masks' lengths do not outlast a restart.

**Nothing the add-on writes in the shared folder follows a link any more.** Several parts of the add-on write there:
- the startup permission fix
- the log scrub
- the link-health heartbeat
- the wake-up and announcement ledger (the wake-up scheduler, the web UI and the wake-up calls)
- the call-quality ledger
- the backup-window record

Most of them run as root, in a folder the phone system's own user can write, and so can anything with write access to the shared folder. A symbolic link placed there could have sent that access to another file, such as the add-on's options: appending to it, cutting it down, or changing its permissions. Every one of them now refuses links and anything that is not an ordinary file. If the wake-up ledger has been replaced that way, a wake-up is no longer judged unanswered because its answer could not be recorded. The add-on says the ledger cannot be written and sends no alert.

**What the voice features heard was being written to the add-on log, whatever "Record Assistant Transcripts" was set to.** The add-on log recorded the words every time one of these recognised speech:
- the operator
- the wake-up menu
- home automation
- dial-a-status
- directory assistance
- the assistant

That log is readable by Home Assistant administrators and kept for about two days, even across a restart of the host. The setting now covers it. With it on, nothing changes. With it off, the log keeps the outcome (the room, the wake-up time, "cancel") and the number of characters heard, but not the words. If the add-on cannot read the setting, the words are left out of the log. The assistant's replies follow the same rule when its voice fails. The speech engine no longer repeats the text it was speaking when it times out.

**The security documentation now says where everything goes.**
- The add-on log carries the full call flow, including every number dialled, the trunk account and phones' network addresses. It also carries recognised speech when transcripts are on.
- The private copy of the phone log carries the full call flow too. The documentation previously said it stopped short of that.
- Three shared-folder ledgers record wake-up times, emergency calls and phone status. A fourth records only when backups ran.
- Home Assistant stores each phone's network address, and the cordless's Wi-Fi network name, as sensor attributes.
- A table lists every part of the add-on that writes in the shared folder, and as which user.

## 0.102.0

**The alarm cordless no longer reports "degraded" on a single number nothing else agrees with. The health monitor also stops counting the outside line as a phone, and waits for the cordless after a restart.**

**A poor score from the cordless now needs a second opinion.** The cordless scores the sound quality of every call itself. On 14 September it scored three calls 2.2 out of 5: a question to the assistant and two wake-up settings. Each score raised a "cordless degraded" alert. For those same calls the phone system's own records, built from reports the cordless itself sends, showed no lost audio and excellent quality. Similar calls that morning scored 4.4. Why the cordless does this is still not known.

A low score now marks the cordless "degraded" only when the phone system saw a problem on the same call: at least 1% of the audio sent to the handset lost, or its quality measure below the line where the phone system stops calling a call "good". Otherwise the sensor stays "ok" and still shows the score, marked `last_mos_uncorroborated`. Every low score is also saved once, whether it counted or not, to a private file, `/data/state/cordless-mos.jsonl`. That file is readable by root only, limited to 512 KB, and never copied to the shared folder. It keeps the handset's full record, the call it was matched to, and why it did or did not count, so the cause can be found from real data.

**The sensor now says how old the score is.** `sensor.switchboard_cordless_health` gains `last_mos_age_s`, the number of seconds since the scored call ended. Before this, "ok" beside "2.2" could not tell you whether that call was two minutes or two hours old.

**A wake-up delivery next to a real call can no longer borrow its confirmation.** Scores from calls that only play something to the phone (wake-up deliveries, pages, announcements) are ignored. The check that ignored them could still be fooled: a delivery that ended a few seconds before an ordinary call was vouched for by that call. Each score is now matched to the call that ended closest to it, and skipped when that call was a playback.

**The outside line no longer counts as a phone.** If half the phones drop and come back between two health checks, you get a notice. The outside line reports its own connection changes in the same log, and it was being counted as one of the phones. A trunk hiccup together with four phones could therefore have reported half of ten phones down. Only phones count now. The outside line's changes are still recorded in the heartbeat file.

**After a restart, the health check waits for the cordless too.** The fast checks after a restart used to stop as soon as the wired phones were back. On three restarts in a row the next check then came five minutes later. After one of them the cordless showed offline for more than four and a half minutes after it had already reconnected. The fast checks now also wait for any phone that has ever connected, for at most about two minutes. A phone that has never connected does not hold them up. During that wait the summary sensor's `worst_rtt_is_partial` now correctly reads `true` while the cordless is missing.

**Heartbeat rows say how long the next wait is.** Each row in `heartbeat.jsonl` now has `next_sleep_s`. The last fast check after a restart used to say "15 seconds" and then be followed by five minutes of silence, which looked like a missed check. The reporting interval Home Assistant sees has not changed, so the staleness alerts behave as before.

**The cordless's call quality is now judged against its own calls, not a neighbour's.** Each score the cordless gives a call is matched against the phone system's record of that same call. The match used to go by time alone. So if another phone's call ended a second or two closer to the cordless's, that other phone's record decided whether the cordless's poor score counted. It could clear a real problem or back up a false one.

The cordless's own call record is now preferred unless another phone's call ended more than 5 seconds closer. A call made to the cordless is recorded under the caller's phone, so its figures never count for or against the cordless. Wake-up deliveries, pages and announcements are still never counted. Over the call history from July to September no two phones' calls were close enough for this to have mattered. The private capture file now also records whether the score was matched to the cordless's own call.

## 0.101.0

**Snoozing a ringing wake-up from its own phone no longer brings a second ring and a critical alert, even when the snooze is still being dialled. The wake-up call no longer opens with seconds of silence. And the record now says who set each wake-up.**

All of this was found in a review of the live system's logs from the morning of 14 September.

**Snoozing counted as sleeping through it.** That morning one handset dialled the wake-up code during three of its own ringing wake-ups and set a later time each time. The phone system only asked whether the wake-up call had been heard. So it rang that handset a second time twice, and sent three critical alerts (the kind that sound through Do Not Disturb) saying nobody had picked up. The person getting them had just picked up.

Now a wake-up set or cancelled on the ringing room's own phone counts as proof somebody is up. The phone is not rung again, no alert is sent, and the ring is recorded as `snoozed` with the new time. The new time then rings and escalates like any other wake-up.

A snooze takes about ten seconds to register, because the phone has to hear the new time first. If the phone system comes to judge the ring while that room's phone is still on a call, it waits up to 90 seconds for the change to land instead of raising the alarm. A room still on a call after that is judged as before.

Changing a wake-up from the dashboard or the operator console does not count, because whoever does that may be setting it for somebody still asleep. Nor does a change made before the ring started. If the record cannot be read, the ring is judged exactly as before.

**Nothing said who had set a wake-up.** The same morning another room's wake-up rang out and raised an alert. Nothing anywhere recorded whether a person had set it, from where, or when. Every set and cancel now writes a line to the delivery record saying where it came from: a phone, the dashboard or the console. A set also records the time it will ring.

**Nearly four seconds of silence before the greeting.** When a wake-up call was answered, the phone system fired the room's Home Assistant scene first. It then waited for Home Assistant to reply before saying a word. That was between 1.7 and 3.8 seconds of silence that morning, and longer whenever Home Assistant is slow. One pickup hung up two seconds into it. The scene is now fired in the background the moment the call is answered, and the greeting follows within about a second. The scene still fires if the call is hung up a moment after answering. Before, hanging up during the silence could cut the scene off in the middle of its request.

**Nobody could tell whether a missed-alarm card had posted.** The helper that posts the "picked up but nothing played" card runs detached from the call, with nowhere to report an error, and it threw away the result. Each call-quality record now says what became of its card: `posted`, `failed`, `disabled` or `skipped`. The copy in the shared folder carries it too. When cards are sent has not changed. The record that a wake-up was heard is now written before the card is attempted, so it never waits on Home Assistant.

## 0.100.6

**The shared-folder copy of the phone log kept your home network's addresses,
and between restarts it kept your SIP account too. Separately, the console
screenshot in the README showed a board that had never connected.**

All three were found in a review of the live system's logs.

**The scrub only ran when the add-on started.** 0.100.4 took the SIP account out
of the readable copy of the log, but only at startup. The outside line writes
that account again whenever its registration has to retry, and on this system
one did nine and a half hours after a restart; it stayed in the shared folder
until the next restart would have removed it. The link-health monitor now
repeats the scrub every time it checks the phones (every five minutes by
default), reading only what has been added since, so anything written is gone
by the next check. If link health is turned off, that service now runs the
scrub on its own instead of sitting idle.

**Your home network's addresses were never scrubbed.** When a phone misses a
health check, the phone system logs an error that includes the phone's address
on your network. Private addresses — the `10.`, `172.16.` to `172.31.` and
`192.168.` ranges — are now replaced with `<private-ip>`. The port and the
extension stay, so the line still tells you which phone.

The scrub cannot lose a line the phone system is writing at the same moment: if
the file grows while it works, it writes nothing and tries again at the next
check. A line still being written is left alone until it is finished.

**The README's console screenshot said "Connecting to the PBX…".** 0.100.5
taught the console to show that until its first check comes back. The example
board the screenshots are drawn from had no check time, so the release rebuilt
the picture with that banner above a fully working board, and two rooms pushed
off the bottom. The example now carries a check time, and a test draws it and
fails if either warning appears.

## 0.100.5

**Opening the operator console briefly claimed the phone system was
unreachable, on a perfectly healthy system.**

The console only talks to the phone system while somebody is actually watching
it — that is deliberate, so it is not logging in and out around the clock for
nobody. The consequence is that the first thing drawn on screen is always drawn
before the first check has come back. That first frame said "Asterisk Manager
unreachable", with every phone showing as offline, for about a second on every
connect.

It now says **"Connecting to the PBX…"** until it has actually asked, and keeps
the unreachable warning for when it has asked and the answer was no. Those are
different things and were being reported identically — the same confusion
between *not yet known* and *known to be bad* that this project has now fixed in
four places.

Caught by a log check: a four-second capture of the board showed the warning and
0 of 0 phones online, while the health record ninety seconds either side of it
read nine of nine reachable.

## 0.100.4

**The readable copy of the phone log is now scrubbed every time the add-on
starts.**

Two different things did not belong in it, and nothing was removing either.

**Call detail from before it was switched off.** An earlier release stopped
writing the dialplan trace — who called whom, and every number dialled — to the
copy that lives in the shared folder, because that folder is visible outside the
add-on and is captured in backups. It stopped new entries and removed nothing
already written; this deployment still held 6,613 of them, 58 carrying a
telephone number, two days later. Those have now been removed here, and will be
removed automatically anywhere else upgrading past that release.

**Your SIP account name, which was still being written.** When the outside line
fails to register, the phone system logs the full registration address —
including the account — as a warning, and warnings still go to the readable copy.
So this was not historical: it would have come back the next time the trunk
hiccuped. The account is now replaced with `***`. The line itself is kept, and so
is the provider's name, because that is what tells you the trunk is flapping.

The private copy keeps everything in full. It is not readable from outside the
add-on, which is the reason the two copies differ at all.

A clean file is left untouched rather than rewritten, and a failure to scrub
cannot stop the add-on starting.

## 0.100.3

**The security document described a leak that had already been fixed, and the
readable log had a delete on a timer.**

A documentation and GitHub sweep, prompted by the log audit.

**The security notes were wrong about what is published.** They stated that the
copy of the Asterisk log in the shared folder carries the verbose class — the
dialplan trace — and that this was deliberate, because a health monitor needed
it. That was true until v0.94.7, which moved the monitor to the private copy and
took the verbose class off the readable one. The document was never updated, so
it told you your call detail was public within your home network when it had
stopped being so two days earlier. Corrected, with the reason the original
decision was reversed.

**What leaked before that fix is still there.** Stopping a leak does not remove
what already leaked, and nothing in the add-on was going to. On this deployment
the readable copy still holds pre-fix lines — the newest dialplan trace in it
predates the fix — including some carrying telephone numbers. The security notes
now say so and say what to do about it; the authoritative copy is the private
one, so truncating the readable copy loses nothing that matters.

**The cap on that file emptied it.** Past 32 MB it was rewritten to zero bytes
rather than trimmed, so the first time it filled, the entire readable history
would have vanished — the exact defect the delivery ledger had and fixed in
v0.77.0, whose note reads "an empty ledger and a quiet, healthy system look
identical to every reader". It now keeps its newest half, cut at a line boundary.

**A log line said the opposite of what it meant.** The first real firing of the
post-restart settling window reported an announcement "queued 117s inside the
settling window" when it had been queued 3 seconds in; the number was the time
remaining, not the time elapsed.

**Measured behaviour is re-derived** against the current ledgers. The delivery
reconciler is no longer listed as unexercised — it has judged real wake-ups and
real announcements — and the detector table now records that the undelivered
wake-up alarm fired five times and was wrong all five, before the release that
fixed it, with none since.

## 0.100.2

**An announcement sent while the phone system was still starting up was
reported as never arriving. True, and useless.**

The add-on restarts Asterisk with it, and the handsets take up to two minutes to
register again. An announcement sent into that gap really does not arrive — but
saying so tells you nothing you did not already know, because the cause is the
restart you just performed. It happened on 2026-09-11: an announcement sent
eighteen seconds after a restart failed because the cordless had not come back
yet, and three minutes later it was filed as undelivered.

Anything sent within two minutes of the add-on starting is now recorded as *not
judged*, with the reason, instead of as a failure. It is recorded rather than
quietly skipped: a request with nothing after it cannot be told apart from one
the system forgot about.

Two minutes is not a new guess — it is the same settling time the health
monitor already waits before it considers the phones finished re-registering.
Two parts of the system answering "has it come back yet?" should not answer it
differently.

Genuine misses during ordinary running are unaffected, which is the point of
the feature and is tested from both sides of the boundary.

**Also: the documentation check added in 0.100.1 had a blind spot, and this
release walked straight into it.** It read outcome names written directly at the
point of use, but the announcement outcomes are written through shared constants
so that two programs spell them identically — so the new one was invisible to it
and went undocumented. The check now reads both.

## 0.100.1

**A log audit found one thing the manual had already fallen behind on, and the
reason it could.**

The previous release added a new delivery outcome — recorded when the second
attempt at a wake-up call is made and fails — and the manual was never told
about it. Anyone reading the delivery log, finding that entry and searching the
documentation for it would have concluded it was not a real event.

The check that was supposed to prevent this only ran one way: it verified that
every name the manual cites is one the software actually writes, which catches
an invented or renamed entry but cannot catch a new one that was simply never
written down — a name missing from the document is missing from what the check
reads. It now runs in both directions.

The wake-up section also now sets out all four ways a wake-up can fail and what
the alert says for each, rather than describing only the last of them.

No behaviour changes.

## 0.100.0

**Two things that were known to be wrong and had been left that way.**

**A wake-up that failed usually told nobody.** There are four ways one can fail,
and only one of them raised the alert. The phone system refusing to place the
call, the second attempt being skipped because the handset was not idle (busy,
offline or unreadable), and the second attempt failing when it was tried — all
three wrote a line to a log file and stopped. The log is not what wakes you at
six in the morning.

The give-away was sitting in the code. A carefully worded sentence for "the
second attempt was not made" had been written, reviewed and corrected once, for
a case that could never reach it: the only path that got as far as sending an
alert was the one where the second attempt *had* been made. The test covering
that sentence reached it by writing an impossible situation into the test itself
by hand. All four paths now go through one place, which notifies before it
returns, so there is no longer a way to record a missed alarm quietly.

Each alert says what actually happened and nothing more — whether the phone rang
twice, rang once, or never rang at all, and if the second attempt was not made,
why. A network blip while placing the first ring is still not treated as a
failure: the wake-up stays due and is tried again on the next pass, as before,
rather than crying wolf. A blip at the second attempt is reported — as the phone
system not being reachable, or as the handset not being available if it struck
while the handset's state was being read.

**The operator board now scrolls.** It never did. A roster taller than the
window was simply cut off at the terminal's last row — the status message first,
then the list of keys just above it, so a little more overflow cost the reminder
of what you could press. Ten rooms and one wake-up already overflowed a standard
window.

The roster now follows the selection and says how many rooms are above and
below, exactly like the lights list has since 0.94.4 — the same rule, shared,
rather than written a second time. On a shorter window the active-call and
wake-up lists give up their rows first and collapse to a count of what they are
hiding, so you are never told there are no wake-ups when there are two. The keys
are never given up.

## 0.99.0

**Four defects of the same shape, found by auditing everything that crosses
between the phone system and the programs that watch it.**

The previous release fixed a name that was quietly reshaped on its way through
Asterisk and then compared for equality on the other side. That turned out not
to be a one-off, so every value that makes that crossing was checked. Four
things came back.

**A caller's telephone number could reach the shared folder unmasked.** Numbers
are masked down to their last four digits before being written to the folder
that is visible outside the phone system and captured in backups — because some
of those numbers belong to people who never chose to be in this system. The
mask only applied if the number was all digits, and a number can arrive with a
leading `+`. The same number therefore leaked or was masked depending on how
the caller's carrier happened to format it, and the caller can choose that. The
mask now applies to anything longer than an extension, which is what the
matching rule in the call log has always done.

**An outside caller could set a wake-up call that could never ring.** Someone
on an outside line, handed to the operator by whoever answered, can ask for a
wake-up. The system identified the room by pulling it out of the phone line's
name — and for an outside line that produced the word "trunk", which it then
accepted as if it were a room. It told the caller aloud that the wake-up was
set. It never could have rung.

**A wake-up the phone system refuses to place used to retry forever.** Every
twenty seconds, for as long as the add-on ran, each attempt writing another
line to the delivery log. That log keeps its newest records and discards its
oldest at a size limit, so this would not merely have added noise — it would
have deleted the wake-up and announcement history the last several releases
exist to create. Refused attempts are now recorded once and closed. A genuine
network outage still retries, as before; those two were previously
indistinguishable and were even being written down twice, under two different
causes, for the same attempt.

**Announcements you record yourself were exempt from audio checks.** Speaking
an announcement into a handset and having the system play one at a handset were
filed under the same name, and the second is deliberately one-directional, so
both were excused from the check that catches a call where your voice is not
getting through. A twelve-second announcement into a dead microphone was
recorded as fine and reported to nobody. They are now told apart.

## 0.98.2

**A test announcement played in full, and three minutes later the system
recorded that it had never arrived.**

The announcement is identified by the name of its audio clip, which is how the
request and the result find each other. The name travels through Asterisk, and
Asterisk was quietly deleting the hyphens from it — so `ann-19-1b411fcd…` went
out and `ann191b411fcd…` came back, the two halves no longer matched, and an
announcement that had just spoken was filed as undelivered. Every announcement
would have been, from here on.

The cause is a character list that says which characters are allowed through. A
hyphen in such a list normally means "everything between these two characters",
and to allow a hyphen itself it has to be written specially. Two lists in this
system wrote it plainly. Only one broke — which is the uncomfortable part: the
other happens to sit in a position where Asterisk reads it the way it was
meant, so identical-looking code behaved differently and nothing in either one
told you which you were getting. Both are now written the documented way, and a
test rejects the plain form outright rather than reasoning about it case by
case.

The match itself no longer depends on any of that. Names are now compared on
their letters and digits alone, so whatever punctuation survives the journey,
the request and the result still recognise each other. That is deliberate
belt-and-braces: the correctness of the fix above is a claim about how one
version of Asterisk reads one piece of punctuation, and whether an alert is
reported as delivered should not rest on it.

Found by firing a test announcement at a real handset immediately after
release. The record it produced is left in the log, where it is an accurate
account of what the software did.

## 0.98.1

**The announcement reconciler shipped in 0.98.0 reported its first failure the
moment it was installed, and it was wrong.**

An announcement went out to the cordless at 6:36 pm and played perfectly — the
call-quality log scored that call `excellent`. It had been sent by the previous
version, which did not yet record that an announcement had arrived. When 0.98.0
was installed nine minutes later, its new reconciler looked back over the
preceding hour, found a request with no matching delivery, and filed "never
arrived" against an announcement that had worked.

Waiting longer would not have helped; nothing was ever going to appear. The
rule that fixes it is that a period the reconciler was not running for is
**unknown, not failed** — the record that confirms an announcement is written
by a short-lived helper that a restart kills outright, quite apart from an
upgrade changing what it writes. Nothing sent before the current run started is
judged at all.

One incorrect record, timestamped 01:45:14Z on 2026-09-11, is left in the log
where it landed. It is an accurate account of what the software did, and the
log is append-only for exactly that reason.

## 0.98.0

**An announcement that rang a phone nobody answered left no record anywhere, so
it was indistinguishable from one that was never sent.**

The announce path recorded that Asterisk had *accepted* the request, and six
different ways for it to be refused, and nothing at all about what happened
after that. When a handset rings and nobody picks up, no dialplan runs, so
there is no hangup handler, no call-quality record, and no ledger entry — the
announcement simply is not there. That happened on 2026-09-01 at 19:05:15: the
cordless rang, was never answered, and the alert vanished without a trace.
Absence in a delivery log reads as "we never tried", which was the one thing
that was not true.

Announcements now end with a verdict. The hangup handler records that the clip
reached the handset, and a reconciler files an "announcement never arrived"
record for anything still unaccounted for once enough time has passed.

Two details that decide whether this works.

**It waits long enough.** An announcement can ring for thirty seconds and then
play for up to ninety, so the obvious two-minute deadline would have reported a
failure for announcements that were still speaking — and only for the longest
ones, which are the alerts most worth getting right. The deadline is computed
from the actual limits rather than picked, and it does not look further back
than an hour: a service that was stopped overnight should not wake up and file
a night's worth of retroactive failures about a window nobody can act on any
more.

**It matches the right announcement.** Each announcement is now named on the
call itself, so the request and the result identify each other exactly. Pairing
them by "closest in time to the same phone" would have matched every
announcement in the current log correctly — but only because the closest two
happen to be eight minutes apart. Three alerts in eight minutes is what a real
incident looks like, and that is precisely when the log has to be right. (As
shipped, Asterisk stripped the hyphens from that name on the way back, so the
two never matched; fixed in 0.98.2.)

An announcement cut off partway through still counts as having arrived, with
how far it got recorded alongside. It did not meet its contract, and the
call-quality log says so as it always has; filing it next to an announcement
that rang out unanswered would erase the one distinction this is for.

Unlike a missed wake-up call, a missed announcement is recorded and not pushed.
An alarm clock has a deadline; an announcement does not.

## 0.97.0

**Four wake-up calls that woke somebody rang the phone a second time and then
pushed a critical alert saying they had not.**

They are all in the ledger. Two stopped at the greeting, having transmitted 1.2
and 3.2 seconds of audio; two stopped during the spoken extras, having
transmitted 14 and 12 seconds. Every one of them reached a sleeper who picked up
the phone, heard the wake-up, and hung up — and every one was scored
`undelivered`, re-rang the handset ninety seconds later, and sent a
Do-Not-Disturb-bypassing push at six in the morning to a person who was already
awake.

Two separate causes, both fixed here.

The delivery milestone was written from the dialplan line *after* the greeting
finishes playing, so it was unreachable for exactly the sleeper the alarm clock
works best on: the one woken **by** the greeting, who hangs up during it.
Asterisk abandons the script the instant the channel drops, so that line never
ran. The hangup handler could see the audio all along — it counts transmitted
RTP packets — and now says so, in the same ledger, from the same verdict the
call-quality score is computed with. Both instruments are read, and either one
is enough; the milestone still proves the greeting played to the end, which the
packet count does not.

Separately, the list of script stages that count as a delivered wake-up was
maintained by hand beside a dialplan that sets them, and had drifted: it named a
stage the dialplan has never set, and omitted two that it does. The list is now
derived from the stage order rather than restated, and a test compares it
against the dialplan directly, so a stage added in one place can no longer go
missing in the other.

The failure this all exists to catch is untouched and still the loudest thing in
the ledger: a wake-up answered in silence — picked up, zero audio transmitted —
is `undelivered`, alerts, and rings again. "Delivered" now requires a full second
of audio to have actually left the box, not merely a packet or two, so a handset
dropped inside the codec's own startup cannot be mistaken for one that woke
someone.

## 0.96.0

**A call that carried no audio was recorded the same way whether or not anyone
answered it — so the one case worth telling you about never did.**

Nine such calls sit in the ledger, all filed identically and all silent. But a
call nobody picked up carried no audio by definition and is not a fault, while a
call somebody *did* pick up and heard nothing on is a real one. Mixing them made
the category too noisy to alert on, which meant the genuine failure could not
raise an alert either.

They are now told apart by whether the call was answered and by how it ended: a
call that rang out, one abandoned while it was still ringing, and one that could
never be connected each say so. Only the answered-but-silent case raises an
alert, and it now does.

**A wake-up could be delivered and still be reported as a failure.** The alarm
scored a wake-up as undelivered unless it reached the very last step of the
script, while the part of the system that decides whether you were actually woken
draws its line at the greeting. Over two days that disagreement produced five
alerts, one of them on a wake-up that had played the whole script — and the
worst-sounding call in the entire ledger raised nothing at all. More than one
stopping point now counts as delivered, which is also a precondition for the
remaining half of that fix.

## 0.95.1

**The previous release got its first boot wrong.** Remembering which phones have
ever registered only helps once something has been remembered, and on the first
start after the upgrade that record did not exist yet. An empty record was read
as "no phone has ever registered", so the house was described as having no
phones expected at all — while one was already back and answering. A count of
expected phones lower than the count actually reachable is worse than the
problem it replaced.

A phone that is registered right now has self-evidently registered, whatever the
remembered list says. That is now taken into account, the remembered list fills
in over the first few minutes, and every later start has the full benefit.

## 0.95.0

**The fleet-health record could not report an outage, and two real ones passed
through it unnoticed.**

Every health sample compares how many phones are reachable against how many are
expected. Those two numbers were never once able to disagree: across 1,316
recorded samples they matched every single time, and the list of phones that are
down was empty in every one. On 19 August and again on 7 September every
extension in the house and the outside line went unreachable together for about
a minute, and the record for those minutes reads nine phones reachable, trunk
registered, nothing down.

The cause was what "never registered" meant. It meant "has not registered since
this program started" — and the program starts fresh on every update. So after
an update, any phone that had not yet come back was treated as a phone that had
never existed: removed from the list of things that are down, and subtracted
from the number expected. The target shrank to meet the score.

It now means what it says. A phone that has ever registered is remembered
across restarts, so one that has not come back yet is reported as down. The
softphone, which genuinely has never registered, stays excluded — a healthy
house still reads nine of nine rather than nine of ten.

**The field naming which phones are missing was absent from almost every
record.** It was written only when it had something to say, so a reader could
not tell "nothing is down" from "nobody looked". It is now always present, and
an empty list is an answer.

## 0.94.7

**The previous release did not fix the telephone numbers in the shared log. This
one does.**

0.94.6 set a level limit on that log, reasoning that the lines worth keeping sit
at one level and the lines leaking numbers sit at a higher one. That reasoning
was wrong, and it was checkable before shipping. The private log has carried the
same limit since 0.84.0 and is still recording the full call trace today — while
carrying none of it on the two days before that limit was added, when it had no
verbose setting at all. It is the setting itself that admits the trace; the
number attached to it does nothing.

Both the lines worth keeping and the lines that leak are the same class, so no
setting on that file can separate them. What separates them is which file the
reader looks at. The fleet-outage detector now reads the private log, which
cannot be read from outside the add-on, and the shared copy keeps only notices,
warnings and errors — no call trace, and so no numbers.

The shared log has been cleaned again in place. As before: a backup taken before
today contains those numbers.

## 0.94.6

**Telephone numbers were being written to a log anyone on the machine can read.**

The readable copy of the Asterisk log, the one kept in the shared folder so it can
be read from outside the add-on, was recording the full dialplan trace — every
step of every call, including the number dialled and the number calling. On the
live system that was fifty-five lines holding three complete telephone numbers:
this house's own, and two belonging to people who had merely called it. The
shared folder is readable by anything else on the machine and is copied into
every backup.

It also quietly defeated a protection already in place. The call-quality summary
deliberately masks the caller's number to its last four digits — and the very
next step of the same call passed the whole number as an argument, which the
trace then wrote out in full. Masking one line while the line beneath it quotes
the same number achieves nothing.

The cause was a limit applied to the wrong file. A previous release recognised
the problem exactly and set a level limit — on the *private* log, which nobody
outside the add-on can read, leaving the shared one unlimited. That is now
corrected, and the shared log keeps only what the fleet-outage detector reads
from it. Verified against the same file: every leaking line is removed, and every
line the detector needs is kept. (This fix proved inert — Asterisk's level number
does not filter these lines — and the shared log kept the trace until 0.94.7
removed `verbose` from it.)

The existing file has been cleaned in place. Anyone who took a backup before now
should be aware it contains those numbers.

## 0.94.5

**The documentation had drifted, and two of its security statements were wrong in
the direction that matters — they claimed more protection than exists.**

The readme still said the telnet console was unauthenticated on your network
and told you to lock it down yourself. That stopped being true five releases ago,
when both standalone consoles moved to your Home Assistant machine only. It also
never mentioned that the console now lives in the Home Assistant sidebar, which
is the change most worth knowing about.

The security note claimed dependency scanning that this project does not have —
every dependency is installed inside the container image, which the scanner
cannot read, so it has never raised anything here. It also had the two console
address settings the wrong way round, said two accepted code-scanning findings
were dismissed when they deliberately remain visible, and stated that turning
either console off leaves the sidebar one alone. Turning off the telnet
console in fact stops the sidebar one working, because that is what it connects
to. And it described an empty sign-in list as the only way the login is off —
a list that fails to parse, or whose entries are missing a name or a password,
switches the login off just as completely.

**A first pass at these corrections introduced three new errors of its own,
caught before release.** It said nothing is published on your network, which is
false — the management port does listen on every interface, and what protects it
is a check on who is connecting, not the absence of a listener. Saying otherwise
removes your reason to care about it. It also generalised the previous release's
scrolling fix to "any list", when only the lights list scrolls and the main board
still cuts off at the bottom — documenting a bug as fixed. And it implied the
sidebar console lacks the session limits the standalone one has, when it has
those and a twelve-hour ceiling besides.

Also corrected: the performance notes claimed version 0.89.0 and 486 tests
(now 0.94.4 and 538), the manual's console section pointed at an address that no
longer answers from another machine, and several places said "the two front-ends"
when there are three.

## 0.94.4

**The lights list now scrolls.** With thirty-four lights across a dozen areas the
list was always longer than the screen, and everything past the last visible row
was simply cut off — at any window size, with no way to reach it. The cursor
kept moving down past the edge, so the lights below were not merely out of sight
but unreachable: nothing you could press brought them back.

The list now follows the cursor, tells you how many lights are hidden above and
below, and repeats the area heading when the view starts in the middle of one —
a light's name without its room tells you something is on but not where. A list
short enough to fit is shown plainly, with none of that.

This also fixes it for anyone using the console over telnet, where the same
truncation applied.

## 0.94.3

**The terminal never told the console how big it was, so long screens were cut
off.** The lights list stopped part-way down with empty space beneath it, and
the same would have been true of any screen taller than twenty-four lines.

The page measures itself when it loads, remembers the answer, and then skips the
work if a later measurement matches. That is sensible for redrawing, and wrong
for the one call that happens when the connection opens — because "the size has
not changed since I last measured" is not the same as "the console has been
told". It never was told, so it used its built-in twenty-four lines and drew
nothing below them.

It now always announces the size on a new connection. It also watches the
terminal element itself for size changes, not just the browser window: embedded
in a dashboard, this page lives in a frame whose height the dashboard sets after
the page has already measured, and that growth does not look like a window
resize from the inside.

## 0.94.2

**Set on a wake-up did nothing, and that was caused by the previous release.**
Holding the room cards still while you type — the fix for the time box being
overwritten — also stopped the thing that put the buttons back. Every action on
a card switched its button off while it worked and relied on the card being
rebuilt a few seconds later to switch it on again. With the card deliberately
held still, that never happened, and a switched-off button silently ignores
every click that follows. Setting a wake-up is the worst possible place for it:
on a Mac, Safari and Firefox leave the cursor in the time box when you click a
button beside it, which is exactly the condition that holds the card.

Every button on a card now restores itself when its work finishes, rather than
waiting for the card to be redrawn. Ring, connect, hang up, transfer,
message-waiting and wake-up were all affected. Setting a wake-up now also says
**Set ✓** — a success you cannot see is indistinguishable from a dead button,
which is why this was hard to tell apart in the first place.

**The wake-up time box was also too narrow to show a time.** It read "12:3" with
the AM/PM indicator cut off, which looks like a truncated value and is actually
a truncated box: the Set button beside it was claiming the full width of the row
and squeezing the field past its own contents. A time field does not scroll or
shorten when it runs out of room — it simply clips, and the first thing lost is
the AM/PM. The field now keeps the width it needs and the button takes what is
left.

If the panel is already open in a tab, reload it: the page is served fresh each
time, but an open tab keeps the version it loaded with.

## 0.94.1

**Two log lines were disagreeing about whether the console was reachable from
the network.** Moving the browser terminal to the local machine in 0.94.0 left
its own startup line still saying "open on the LAN", three lines below a notice
that correctly said the opposite. Whichever one a reader believed, there was no
way to tell which was stale — and on a question about who can reach a terminal
that rings phones, that is worse than either line alone. It now reports where
the terminal is actually reachable from, rather than inferring it from whether a
password is configured.

## 0.94.0

**Setting a wake-up in the dashboard no longer fights you.** The room cards are
rebuilt every four seconds to keep their status current, and that rebuild threw
away whatever you were typing into a room's wake-up time box — reported from use
as the numbers overwriting themselves. Saving the half-typed value and putting it
back is not possible; a time field reports nothing at all until every part of it
is filled. So the cards now simply hold still while a field in them is focused,
and resume the moment you click away. Everything else on the page — the header,
the banner, the active-call list, the list of wake-ups already set — keeps
updating throughout.

**Both console listeners now default to your Home Assistant machine only.** The
telnet console and the standalone browser terminal used to listen on every
network interface, and neither has authentication of its own that is on by
default. Since the previous release the same board is available in the Home
Assistant sidebar, where your HA login is the only login, so there is no longer
any reason for either to be on the network. Existing installations keep whatever
you have configured — this changes what a fresh install starts with, and the
live setting is changed separately.

**A transient glitch could put the terminal back on the network.** If the add-on
read a blank configuration value mid-reload — which does happen during a config
change — the browser terminal's address fell back to "all interfaces" until the
next restart. It now falls back to the local machine instead. A terminal that is
briefly reachable from fewer places is a far cheaper failure than one briefly
reachable from more.

**The manual's default values are now checked against the schema.** Nothing
compared them before, and this project has already shipped a documented default
that had been wrong for two releases — an error that is invisible in review,
because each file looks right on its own, and costly in use, because the reader
believes the manual.

## 0.93.0

**The operator console is now in the Home Assistant sidebar.** Open the
Switchboard panel and press **Console**. It is the same board as the telnet and
`:8100` terminals, but served from the Ingress port — so Home Assistant's own
login is the only login. There is no second password to configure, and nothing
new is exposed on your network. It works in the mobile app.

The `:8100` terminal still runs and is unchanged; a later release will turn it
off once the new one has been used in earnest.

**Two costs of that move, stated rather than buried.** The terminal now runs
inside Home Assistant's own browser origin, so a scripting bug in the console
page would be a bug against your Home Assistant session and not merely against a
terminal on its own port; the page is therefore served only the two files it
needs, from a fixed list. And the console URL must end in a slash — the page
loads its assets relatively, so the slashless form resolves them one level up.
That form now redirects, and the page says plainly when its assets are missing
instead of showing a spinner that never resolves.

**The guard on the management port was the wrong shape for this.** It rejected
any caller that was not the Supervisor, which is what makes that port safe
despite being reachable on the network — but it only ever ran for ordinary web
requests. A terminal socket is not an ordinary web request, and would have
arrived with no check at all, on the one port that cannot be switched off
because it is the panel itself. The guard now covers both, and the network
exemptions that exist for two devices which cannot use Ingress are confined to
the request type they were written for. The list of permitted callers is now a
single address: the loopback entries it used to carry are, on this add-on, the
*host's* loopback and shared with everything else on the box.

**A resize message would have been read as board commands.** The browser sends
its window size as text, and the check that recognises it was written for a
different transport where it arrives as raw bytes — a comparison that is simply
false for text, with no error. The message would have been typed into the board
as keystrokes instead, and the board reads single letters as commands. The page
sends that message the instant it opens. The first letter to take effect is the
`p` of `type`, which asks whether to page every room and then ignores every key
but a yes or a no — so opening the console would have left the board one Enter
or `Y` away from paging the house. Had the selected room been on a call, the `t`
before it would have opened a transfer instead, and the rest would have been
ignored. Found before shipping; the check now normalises the message first, and
refuses to type anything that looks like a control message.

**The console runs without blocking the phone system.** The web server handles
one thing at a time, and the older terminal's design waits on its socket — which
on a quiet board means waiting for seconds at a stretch. Lifted as-is, opening
the console would have taken the dashboard and every call-control button offline
for as long as the tab stayed open. The new bridge never waits.

## 0.92.0

Groundwork for moving the browser terminal behind Home Assistant's own login.
Nothing changes about how the system behaves today; this removes a hazard that
sat in the path of that work.

**A file was named after a package we were about to install.** The console web
terminal's protocol helpers lived in `wsproto.py` — which is also the name of one
of the two WebSocket libraries a Python web server can be told to use. Nothing
was broken, because that library was not installed. It would have broken the
moment it was, and it would have broken *invisibly*: inside the add-on the local
file wins, so the web server would have crash-looped and taken the sidebar panel
and every call-control endpoint with it, while on a developer's machine the real
library wins and every test passes. A collision like that is invisible to exactly
the tests that would have to catch it. The file is now `consoleproto.py`, and a
new test compares the names we ship against the packages the image installs, in
both directions, so the next one is caught before it ships.

**Stale compiled Python could have undone the rename.** The image is built from a
checkout, and the build copied in whatever compiled files a developer's machine
had left behind — including one for the old name. Python will happily import
compiled bytecode whose source has been renamed away. A build-exclusion file now
keeps them out.

**A test helper was leaking global state into every test that ran after it.** It
put a directory on the import path and never took it off, and left modules cached
under bare names, so a later test importing one of those names could silently get
this helper's copy. It now restores both. While there, a deprecated import call
that Python 3.15 removes was replaced.

## 0.91.0

**The reference tables are now sorted so you can find things in them.** Eleven
tables across the manual and the performance notes were in the order someone
happened to write them down — which is fine to read once and useless when you
already know the name of the thing you are looking for. They are alphabetical
now, sorted within their existing sections so the grouping from everyday
settings down to advanced ones is unchanged. The P-code table for the gateway
was a variation on the same problem: it looked ordered and was not, so it is now
in numeric order.

**Twenty tables were deliberately left alone, because their order carries
meaning.** A call-quality distribution is sorted by how often each verdict
occurred, and that frequency is the whole point of the table; alphabetising it
would also have scattered its summary row into the middle. The voice-assistant
latency table follows the pipeline in the order the stages actually run. The
gateway port-configuration table follows the order the fields appear on the
gateway's own web page, so you can work down the screen. And the dial-code
tables are already in the order you would look a code up in.

One passage in the performance notes refers to "that last row", so any future
reordering needs to check the surrounding prose as well as the table.

## 0.90.0

A sweep of every document, test, workflow and note against the code as it now
stands. Nothing here changes how the phone system behaves — it corrects things
the project said about itself that were no longer true.

**A stray file has been removed from the top of the public repository.** A
mis-quoted shell command in the v0.81.0 release captured its own error message —
`zsh:1: unmatched "` — into a 19-byte file whose name was the broken quoting.
It had been committed, published, and sorted to the very top of the repository's
file listing, above the README, in every release since. It contained nothing
private; it was simply the first thing a visitor saw. Nothing local would ever
have flagged it: the working tree was clean and the ignore rules did not cover it.

**The release-pipeline summary described the mechanism that does not work.** Every
release printed a note saying the manual attaches when the release is published.
That is precisely the event GitHub withholds for a release created by a bot — the
cause of fifteen releases shipping without a manual, which v0.81.0 fixed by
dispatching the documentation build explicitly. Two files were corrected then and
this third was left describing the broken path. A duplicated condition in the
documentation workflow is tidied at the same time.

**Two documents claimed every version is tagged. One is not.** `v0.42.1` has a
changelog entry and a merge commit but no tag and no release — tagging was a
manual step until `v0.46.1`, and that one was missed. Rather than mint a tag now
(which would set the release machinery running against seven-week-old sources),
both documents now state the exception and name the commit.

**The performance notes carried a stale version, a stale test count, and one
date too many.** They said version 0.88.0 at head 0.89.0, and 473 tests where
there are 486. The date line was worse than stale: a single "data as of" across
the whole document is the exact mistake its own rules warn about, since the call
figures were measured on one day and the hand-verified emergency calls happened
after. Each figure now states its own scope, and there is no file-level date.

## 0.89.0

**`933` works, and it is no longer the number nobody has dialled.** `933` is the
FCC's number for testing an emergency setup without engaging dispatch, and until
now it had been reasoned about rather than tried — it is generated by the same
loop as `911`, so it "almost certainly" worked. A test call from the cordless
handset confirmed it end to end: the call answered, played the spoken notice
from the µ-law file, was tagged as an emergency attempt in the call ledger, and
finished with no warning, error or notice anywhere in the log.

It also happened to cover the one handset the earlier `911` test could not. That
test came from a wired phone; this one came over WiFi, and the two reach
Asterisk by different paths. The µ-law prompt shipped in 0.82.0 is now confirmed
on both.

**The unanswered-call fix is confirmed in the direction that actually matters.**
Its first verification counted warnings and found none, which looked like a
complete answer and was half of one: a check jammed permanently "on" would
produce exactly the same silence, while quietly throwing away the call-quality
figures for every call in the house. The `933` call was an *answered* call, so it
exercised the other side — the check correctly declined to skip, and the call's
audio statistics were read as normal. Both directions are now observed rather
than argued.

**`933` could have gone silent without any test noticing.** The tests that
covered the emergency numbers searched the whole dialplan for the spoken notice,
and `911` alone satisfied that search. A `933` that answered the call and then
sat in silence — the exact failure the extension exists to prevent — passed all
485 of them. So did a `933` that spoke *before* answering, which on an analog
handset can mean the caller hears nothing at all. Both are now caught, checked
against each number's own block instead of the file as a whole.

## 0.88.0

Two test calls settled two things that no amount of reading could.

**A phone that rings out no longer fills the log with warnings.** Every
unanswered call used to leave four warnings behind, because the code asked
Asterisk about audio statistics that a call nobody answered does not have. The
first attempt to stop that, in 0.77.0, asked the wrong question — it checked
whether the call had negotiated audio, which the calling phone always has — and
the warnings kept coming while two releases of notes said they had stopped.
Since 0.83.0 it asks whether anyone answered.

That could not be tested from a keyboard: it needs a real handset ringing out,
and the machine cannot make one do that. Two have now happened, and the last
warning of that kind anywhere in the log is from the final unanswered call
before the change. The record is closed by evidence rather than by argument.

**Dialling 911 from a wired phone reaches the spoken notice.** Also unprovable
without a handset, and it now has one: the call ran the emergency extension,
played the "these phones cannot reach emergency services" recording, and left a
record of the attempt. That confirms three things at once — the gateway passes
`911` through to the add-on, the notice plays rather than a busy tone, and the
attempt is logged.

It also confirmed something incidental and pleasing: the log names the µ-law
copy of the recording, not the original. Prompts began shipping in the format
the phones actually speak in 0.82.0 so that playing one stops converting it in
real time, and this is the first direct sight of Asterisk choosing the converted
file. Until now that was inference from file listings.

`933`, the number for testing an emergency line, has still never been dialled
here — it is answered by the same notice, but nobody has confirmed it out loud.

## 0.87.0

Finishing the documentation sweep turned up two things that were not
documentation problems.

**Leaving the wake-up alert target blank never turned it off.** The setting is
read into a variable and given a default, and the form used gives that default
to an *empty* value as well as a missing one. So blanking the field quietly put
the original target back. Three documents and the script's own comment all said
blank disables the alert; they were describing the intention, and the one line
that decides it disagreed. The line now treats blank as blank, which makes every
one of those statements true as written.

**A caller's telephone number was still reaching the shared folder.** In
0.81.0 the call-quality records written there were changed to keep only
the last four digits of anything that is not an extension. The same number was
also being written a second time, in the human-readable log line beside each
record, and that log goes to the same shared folder in full. Measured on the
running system after the earlier fix: fourteen such lines, two distinct numbers.
Redacting one writer and not the other left the disclosure in place and the
record of it looking closed. Both are truncated now, by the same rule.

**And the manual, finished.** The previous release corrected the statements that
had become false; this one fills what was missing and settles two places where
the document argued with itself.

It explained that the assistant's log cannot be read without a shell and then,
fourteen lines later, told the reader to open a shell and read it. Both were
meant to be true — the file is out of reach of a file browser or another add-on,
and not out of reach of whoever administers the machine — and now they say so.
It described announcements pushed from Home Assistant as unmeasurable in a
paragraph directly beneath a sentence listing them among the things that are
measured; the first had been out of date since 0.57.0 and is gone.

Newly written down: the second outage detector, which catches a failure that
begins and ends between two health checks — the only one this system has had
lasted 119 seconds and fell inside a single gap; the third reason a quality
reading is thrown away, which is the one that decides whether a call reads
"excellent" or "unknown"; transfers, which have been writing quality records
since v0.77.0 and were listed nowhere; where each ledger actually lives, so a
reader can find the files the manual keeps referring to; and that the announce
feature needs speakers configured before it will do anything at all — the
default is now empty, so a fresh install dialling that code is told there are
none.

## 0.86.0

The manual, checked line by line against the code it describes — and a bug in
last release's own fix.

**The alert that was fixed for over-claiming had started under-claiming.** Two
releases ago the wake-up escalation stopped asserting "the phone rang twice"
when it could not know that. The replacement recorded whether the second ring
went out — into a variable that was discarded a line before it was saved, on the
one path where the ring actually happened. So the alert now said the second
attempt had been skipped on every call where it had not been. The flag is
written where it is read, and the test that missed it no longer sets it by hand:
it rings the phone and lets the code record what it did.

**The security policy understated what a log holds.** Its table of where
Asterisk writes said the private log carries only notices, warnings and errors.
That stopped being true two releases ago, when that log started recording
whether the phones were reachable. A document a reader consults specifically to
learn what is written down should not be the last to know.

**Thirty-one other statements were wrong**, most of them about behaviour that
changed underneath them. The manual said the durable log ignored one setting
when it now ignores it differently; that announcements pushed from Home
Assistant could not be measured, which stopped being true in 0.57.0; that
seven speech features hold the recogniser in memory, while listing six. It told
readers that `933` reads back what a carrier would see — it does not, and that
one mattered more than the rest, because it describes something a person might
rely on in an emergency and it is answered here with the same "not carried"
notice as `911`.

One sentence appeared twice in a row, joined by a semicolon, in the emergency
section. That was mine, from five releases ago.

**And four releases of behaviour were undocumented.** Saying "no" now ends a call
with the assistant; two voice failures end one rather than looping in silence;
prompts ship in the format the phones actually speak, so playing one no longer
converts it; and an announcement refused once no longer suppresses its own
retry. The manual now also names the ledger files by path and lists every
outcome each one writes — which it had never done, so a reader could see that
outcomes existed without being able to find them.

That last part is now checked rather than trusted. The outcome names in the
manual are read out of the manual itself and each one must be a string the code
actually writes, so a name that drifts or is invented fails the build. Deriving
them from the document rather than from a list kept beside the test is the whole
point: a checker that decides for itself what to check is only checking itself.

## 0.85.0

**An announcement that was refused once could never be delivered again.**

The add-on suppresses an identical announcement repeated to the same phone
within a few minutes, on the reasonable ground that the same words twice in a
row are noise. The suppression window was started by the check itself, before
any of the reasons an announcement can be turned away had been considered —
before the handset was found to be unreachable, before it was found to be busy,
before the clip was found to be too long.

So an announcement refused because the handset was not registered started a
suppression window anyway. The caller retried, as an alerting system should;
that retry was answered "duplicate" and pushed the window forward. The next
retry did the same, and the next. Every attempt renewed the very window it was
trying to outlast, and nothing was ever played. The systems that retry are the
ones announcing something worth repeating.

The window now begins where an announcement is actually sent to the phone, and
nowhere else. Every path that turns one away leaves it untouched, so a retry
after a refusal is treated as what it is: a fresh attempt at something that
never happened.

This also restores the behaviour the window was meant to have. Because a
suppressed repeat used to extend it, a system sending the same words on a timer
faster than the window could be locked out permanently after its first success.
Suppression is a rate limit — one playback per window — not a gate that closes
for good the first time you knock twice.

## 0.84.0

The last of the open findings from the September audit, and one of them turned
out to rest on something none of the findings had noticed.

**The system could not tell a phone that rang from a phone that never rang.**
Every call this add-on places is asked for asynchronously: it hands the request
to Asterisk and is told "accepted" immediately, long before anything reaches a
handset. If Asterisk then cannot reach the phone — because it has not
re-registered after a restart, say — that failure happens later, on its own
thread, and is announced on a channel nothing here was listening to. Five such
failures are in the log, four of them to the cordless, three during the minute
after a restart.

So a wake-up that never rang anybody was recorded as rung, the alarm was used
up, and ninety seconds later the same request went out again unchecked. Then, if
that also produced nothing, somebody was woken by a critical alert on their
phone at six in the morning reading *"The phone rang twice and nobody picked
up"* — about a phone that had not rung once.

The second attempt now gets the same check the first one does, and is recorded
when it is skipped. The alert says only what is known: rung twice, rung once, or
not rung at all because the handset was not there. (As shipped it did not: the
skipped case raised no alert and a real second ring was reported as skipped —
repaired in 0.86.0 and 0.100.0.)

**The long-term log recorded everything about this system except whether the
phones were reachable.** Those events are emitted at a detail level the durable
log did not keep, so across twenty-five days it held none of them — and the
one whole-house outage this system has had, the event that log exists to
explain, was unanswerable from it. The readable copy did have them and is
size-capped, so the record aged out of the only copy that kept it. The durable
log now keeps reachability and only reachability: one level up, not the entire
call trace, which would put a great deal of noise on a disk that never forgets.
(Not only reachability: the `verbose(2)` level number does not filter, so from
this release the durable log also carried the dialplan trace — see 0.94.7.)

That disk never forgetting was itself the problem — nothing had ever bounded
that file. It is bounded now, at boot, before Asterisk opens it, keeping the
newest half rather than deleting everything, which is the mistake three other
logs here made before.

**A silent assistant now says so and hangs up.** Its own documentation promised
that a voice failure ends in a spoken apology rather than silence. It did not:
one line had no recorded fallback at all, so with the voice engine down a caller
heard a beep, eight seconds of nothing, "one moment", and then nothing — five
times, for a minute and a half, holding a handset to a machine that had stopped
talking. Two failures now end the call properly.

Two, not one, and the reason is measurable: a long answer can outrun the voice
engine's time limit while the engine is perfectly healthy, so one failure is a
slow sentence and two is a broken voice.

**Also closed from the same audit, by evidence rather than by code:** dial `47`
now reaches the assistant from the wired handsets, which the audit could not
confirm at the time; the wake-up documentation already describes what happens
when nobody answers; and the device-health monitor the audit thought was
undocumented has had its own section all along.

## 0.83.0

**A fix that did not work, and said it did.** Since v0.77.0 the call-quality
hook has claimed to stop four warnings appearing in the log every time a phone
rings out unanswered. It never stopped them. A handset rang out for the first
time since that release, and the log recorded all four exactly as before.

The check asked whether the channel had negotiated an audio format, on the
theory that a call carrying no audio would not have. But the channel running the
check is the one that *placed* the call — it negotiated audio perfectly well when
it dialled. What it never got was the far end picking up. So the check asked a
question that was always answered "yes, there is audio here", on precisely the
calls it existed to catch.

It now asks whether the call was ever answered, which is a plain call-record
fact and touches no audio at all. The older check that follows it stays, because
the two catch different things: a call nobody answered, and a call that was
answered but still carried nothing.

**Recorded here because the manner of the failure matters more than the
failure.** This was shipped as fixed, described as fixed in two releases, and
covered by a test that confirmed the check ran in the right place — which it
did. Nothing verified that the check could ever be true. It took a real phone
ringing out, twice, to find out. The test now also requires the check not to ask
the audio layer anything, which is the property that was actually missing.

**Two corrections to the measured-behaviour record.** It still described the
telephone-number exposure in the shared folder as unfixed; that was repaired two
releases ago, including the one historical entry, and the file now holds none.
And it carried the wrong version stamp.

## 0.82.1

**Hotfix: the assistant's ledger was being reopened to the group on every
restart.** The file that can contain the words people say in their own home is
created private to the one process that writes it. A separate routine that
prepares the state directory at boot then set every file in that directory to be
group-readable — which is right for the three stores that a background service
and a phone script genuinely share, and wrong for this one.

So the file was created correctly and quietly widened a few minutes later, and
had been group-readable on the running system since the first call. It stays
inside the add-on either way, where nothing outside can reach it, so nothing
escaped. But the design said private and the machine said otherwise.

The boot routine now widens only the three files that are actually shared, and
leaves everything else alone. A new store that needs group access has to say so.

**The test that should have caught this was agreeing with the code and
disagreeing with the machine.** It asserted the mode of a file it had just
written itself, so it never saw the boot routine at all. It now runs that
routine against a temporary directory and checks what comes out — including the
lock files, whose first version of the fix I would also have got wrong.

## 0.82.0

Two findings from the first calls made after the assistant learned to keep a
record of itself.

**Declining did not end the call.** The assistant asks "Anything else?", and the
natural answer to that is "no" — which was sent to Home Assistant, matched
nothing, and came back "Sorry, I couldn't understand that." The caller then had
to say something longer to get out. It happened on a real call and it is now
fixed: a bare decline ends the call, as do "nope", "nah", "no I'm good" and
"that's it".

The reason it was not simply added to the list of words that hang up is that
"no" appears inside real commands — "no, the kitchen one" — and a hang-up word
ends the call wherever it appears. A decline only ends the call when the whole
sentence is one, so "no, turn on the kitchen light" is still a command.

This was invisible before 0.80.0. Nothing had ever recorded what the assistant
said back, so a turn that answered the caller and a turn that told them it had
not understood looked identical everywhere.

**Every spoken prompt was being converted, on every playback.** All 28 recorded
prompts ship as 16-bit PCM, while every phone in the house speaks G.711 u-law
and nothing else. Asterisk converted each prompt in real time each time it
played — including all eight legs of a house-wide page at once. Each prompt now
also ships in u-law, and Asterisk picks the one that matches the phone, so the
conversion stops happening. The originals stay: they are the editable masters,
and a test now fails the build if the two ever drift apart or if a new prompt
arrives without its pair.

To answer the question that prompted the look: **nothing is transcoded between
codecs, and nothing ever has been.** Every phone and the outside line are
configured to speak u-law only, so no other codec can be agreed on. The
conversions above are between u-law and Asterisk's internal working format,
which is a different thing — one is unavoidable (speech recognition needs raw
audio) and the other, until now, was not.

**Also measured for the first time:** a turn with the voice assistant costs the
caller 10 to 17 seconds, about seven of which are the machine thinking. Speech
recognition is the floor at a very consistent 2.7 seconds. Recorded in
[PERFORMANCE.md](PERFORMANCE.md), along with the wired-versus-cordless jitter
gap, which is two orders of magnitude on the same PBX at the same moment.

**And a correction:** the documentation screenshots were reported as 37 releases
stale. They are not. The refresh job could not run at all until the previous
release fixed it; now that it can, it re-renders both images from the live
interface code and produces files identical to the committed ones — because
neither rendered surface has changed since. They were dated by their last commit
rather than checked, which is the same mistake as calling a field's ship date a
measurement.

## 0.81.0

Documentation, checked against the code rather than against memory — and one
disclosure the checking turned up.

**Other people's telephone numbers were being written where they could be read.**
On a trunk call the call-quality record has no extension to store, so it stores
the number instead: the caller's on the way in, the dialled digits on the way
out. That record is mirrored to the shared folder, which is readable from
outside the add-on and included in backups. Forty-five of the last 252 calls had
a complete number in them. Ten belong to people who rang this house and two are
numbers it dialled, none of whom had any say in the matter; 32 of the
remaining 33 were the household's own caller ID.

The mirror now keeps only the last four digits; the private copy, which cannot
be read from outside, still holds the number in full. The mirror was made
deliberately complete on the argument that a partial copy is "not a smaller
truth, it is a different claim" — which was reasoned about having every field
for auditing, and never about who could read them.

**The printable manual stopped being attached to releases fifteen releases ago.**
Every release from v0.69.0 to v0.80.0 shipped without one while the README
promised it with each. Nothing was broken, exactly: the workflow that builds the
manual waits for a release to be published, and a release created by automation
does not announce itself that way. Every workflow in the chain stayed green
because each did its own job correctly and no one owned the gap between them.
The release now asks for the manual explicitly instead of waiting to be told.

While looking, two more: the manual has been carrying two tables of contents
because the code that removes the hand-written one was looking for a heading
that does not exist and quietly gave up when it could not find it; and the
committed screenshots are from v0.42.2.

**The add-on shipped this author's own two speakers as everyone's default.**
`announce_players` came preset to two entity IDs that exist in exactly one
house. Anyone else installing it got announcements aimed at devices they do not
have, and this household's room names in a public repository. It now ships
empty.

**Corrections to things the manual asserted that were no longer true:** the
wake-up reconciler waits for a *spoken* milestone rather than a pickup; the
round-trip alert fires on a call's mean or peak, not on a 400 ms last reading;
seven speech features hold the recogniser in memory, not six; a wake-up that was
answered and played nothing now alerts, which is the one exception to playback
legs never alerting; and the reference gateway dial plan admitted neither the
voice assistant on `47` nor `911` — which meant following the manual exactly
produced a house where the emergency notice could not be dialled.

The README had never mentioned the voice assistant, `911`, or `933`. The
security policy sat somewhere GitHub does not look for one, so the repository
offered no way to report a vulnerability privately; there is now a policy at the
root. And that policy described two places Asterisk writes its log when there
are three — the omitted one being the copy readable from outside the add-on.

**New: [a record of what the system actually does](PERFORMANCE.md)**, measured
from its own ledgers rather than from intent. Call quality over 252 legs, link
health over 1,704 cycles, and — the part worth reading — which alarms have ever
gone off. Five of six never have, and the document separates the ones that are
quiet because nothing is wrong from the one that could not have fired if
something were.

Its first draft got eight numbers wrong, including counting the day a field
shipped as though it were a measurement. That is recorded in the document
itself, because the mistake it describes is the one it exists to catch.

## 0.80.0

The voice assistant kept no record of itself, and now keeps one that stays where
it belongs.

**Nothing it did survived the call.** Its diagnostics went to a plain
`stderr.write`, and an AGI's stderr never reaches Asterisk's logger — it lands
raw in the container's own log and is gone when that rotates. Verified on the
running system rather than assumed: neither durable log file contains a single
line from it. Nothing measured how long anything took. And the assistant's
*reply* was in a worse position than the question, because the code built the
sentence to speak inline as a function argument and never kept it — so the half
of "what it heard and said" that tells you whether the answer was actually
correct existed nowhere at all.

Each turn now writes one line to `/data/state/assistant.jsonl`: what was heard,
what was replied, how long recognition, Home Assistant and the voice each took,
and why a turn that produced nothing produced nothing.

**That last one used to be five different things wearing the same face.** A
recogniser that failed to start, one that timed out, one that errored, a
whisper-server that hung, and a person who simply said nothing all arrived as an
empty string and were counted identically. Silence is the only one of the five
that means the system is healthy, and it was indistinguishable from the four
that mean it is not. Each now says which it was. Asterisk's reply to the
recording request — which carries how much audio was captured and whether the
caller stopped talking, hung up, or pressed a key — was being discarded
entirely; a caller who put the phone down mid-sentence and one who said nothing
were the same event.

Rows are written as each turn ends rather than collected and saved at the end.
Asterisk terminates the assistant outright when the caller hangs up — no
handler, no cleanup — so anything held back for a tidy write at the end would be
lost on precisely the calls that went wrong.

**Where it is kept was the whole design.** The obvious way to make a diagnostic
durable here is to send it through Asterisk's logger. That would have been the
worst available choice: the log class it lands in is written to the shared
folder, which is readable from outside the add-on and captured in backups *by
design* — that is what the folder is for. A single line carrying a transcript
would have moved household speech out of a temporary log and into a permanent,
readable one. So the ledger is written to the add-on's private data instead,
which cannot be read from outside at all, and it has no shared-folder copy —
unlike every other ledger here, deliberately.

`assistant_transcripts: false` keeps every timing, outcome and failure reason
and withholds only the words, replaced by their length. A privacy switch that
also blinded the operator would simply be left on.

**And the rules are now tests rather than habit.** There was no check anywhere
stopping a real address, a real phone number or a transcript from being
committed to what is a public repository — the discipline was one person
remembering. There is now: the build fails on any of them, on any ledger that
writes speech where it can be read from outside, and on any voice script that
routes speech through the logger. One source comment claimed AGI output reached
the Asterisk log; it does not, and being wrong it very nearly justified sending
more speech that way on the grounds that it "already leaked".

**Also fixed:** a recogniser that timed out and then failed to die quietly could
raise a second error from inside the cleanup for the first one, which would end
a live call. And the cordless-handset tool now takes its password file from the
environment instead of a fixed path, and its notes no longer read as one
person's installation.

## 0.79.0

Two detectors that could not fire. Both had been built, shipped, and wired to
nothing — which from the outside is indistinguishable from never having built
them, because a detector that cannot fire and a system with no faults produce
exactly the same silence.

**Every phone in the house dropped at once, and every monitor read healthy.** On
2026-09-01 at 01:00:07 all eight wired ports on the gateway went unreachable
within fifty seconds, each reporting a round-trip of zero. They came back
between 01:01:13 and 01:02:06, the first ones at nearly a second and a half of
latency. For 119 seconds not one antique phone in the house could be reached: an
incoming call, a wake-up, or a 911 dial would have failed.

The whole event fell inside a single gap between health checks, which run every
five minutes. Both surrounding samples read nine of ten phones reachable, so
every monitor reported healthy straight across it.

The repair for this was already written. `endpoint_transitions()` reads
Asterisk's own log — which records every reachability change as it happens, not
whenever a sampler wakes up — and has been writing the list of extensions that
dropped into the heartbeat file since v0.65.0. Nothing read it. The fleet-outage
alert continued to run entirely off point samples, which is the one thing that
provably cannot see this.

It has a consumer now, using the same threshold as the point-sample detector so
the two cannot disagree about the same fleet. A drop that is still in effect
stays the point-sample detector's to report, and escalates as it always has;
this one covers the drop that already healed, and says so plainly rather than
implying the phones are down right now. A gateway re-registering after a restart
fills the log with recovery lines and is not a drop — worth stating, because
there were nineteen restarts in the six days this audit covers.

**And the speech recogniser could be reported as switched off, but never as
dead.** The health probe keeps its own copy of the list of features that hold
the recogniser in memory, and that copy was one behind: the dial-47 voice
assistant was added to the real gate in v0.69.0 and never added here. On an
install where the assistant is the only speech feature turned on, the probe
concluded nothing needed the recogniser and returned "disabled" without ever
checking — so the one feature that depended on it could fail with the health
check reporting normal.

The list is now derived from the gate itself rather than restated beside it. A
shell script is invisible to Python and unit tests set the flags directly, so
only a test that reads both files can see them drift.

## 0.78.0

The alarm clock. A wake-up call is the only feature here with a hard deadline,
and the audit found the system was quietest about its worst failure.

**A wake-up that was picked up in silence counted as delivered.** On 2026-09-02
at 06:15:21 the cordless answered a wake-up and the far end dropped one second
later, during the pause before the greeting. Asterisk transmitted zero audio
packets: somebody reached for a ringing phone at six in the morning and heard
nothing at all. The scheduler filed it as ANSWERED and consumed the alarm, and
every ledger, sensor and notification path read healthy.

The cause was a milestone that meant less than it looked like it meant.
`answered` is written the instant the leg is picked up, before a word is played,
so it proved a pickup and was being read as proof of delivery. There is now a
second milestone, `spoken`, written from the dialplan immediately after the
greeting has played — Asterisk abandons an extension the moment the channel
drops, so reaching that line is proof the greeting reached a live channel. The
scheduler joins on it instead.

It sits after the greeting and *before* the time is read, deliberately. A
sleeper who picks up, hears "Good morning" and hangs up is awake, and the
penalty for calling that a failure is a second ring and a Do-Not-Disturb-
bypassing push at six in the morning. A false alarm there costs more than the
extra precision would buy.

**And the ledger scores it honestly.** That same call reached the quality ledger
as `quality: "unknown", notify: false` — the least alarming verdict it can
produce, because score-based grading has nothing to grade when no audio was
sent, and no rule read the `stage` breadcrumb the record already carried. Both
facts were in the record: a stage at all means the leg was answered, and
`txcount` says whether anything reached them. An answered delivery that
transmitted nothing, or that stopped before its final stage, is now
`undelivered` and says which. Only the wake-up alerts on it — a page or an
announcement cut short is worth recording and not worth waking anyone over.

**The escalation says which failure it was.** A phone that never rang through
and a phone that was picked up in silence are different problems, and the person
woken by the push at the end of the ladder is the one who has to tell them
apart.

**Announcements record their dispatch.** The announce path wrote six different
failure outcomes and no success one, so an announcement that rang out left
nothing in any ledger — no delivery record, and no call-quality record either,
because the leg was never answered. Absence in a delivery ledger reads as "we
never tried". It now records `originate-queued`, the announce counterpart of the
wake-up side's `ring-queued`: both mean AMI accepted the Originate.

## 0.77.0

The call-quality ledger, audited against six days of its own output. Fourteen
findings, and most of them are the same shape: a field that read as a
measurement while measuring nothing.

**The ledgers no longer delete themselves.** All three append-only JSONL files —
call quality, wake-up delivery, and the RTP heartbeat — enforced their size cap
with `open(path, "w")` followed by `pass`, which truncates to zero bytes. The
comment above one of them read "Truncating keeps the newest records, which are
the ones a reader wants", describing the exact opposite of what the code did. At
the cap the entire forensic history vanished, and vanished silently: an empty
ledger and a quiet, healthy system look identical to every reader. They now keep
the newest half, cut at a record boundary and rewritten in place so anything
tailing the file keeps reading it.

**The 400 ms round-trip alert could not fire.** It was tested against
`CHANNEL(rtcp,rtt)` — the last RTCP round, one arbitrary draw — whose observed
maximum across 55 legs was 163.62 ms. The same records carried a peak of 845.93
ms in a field the scorer was never handed, because the distribution was derived
ten lines *after* the call that needed it. Round-trip is now scored on the mean
and the peak. On the measured population that flags exactly one call, which is
the right answer and not the zero the old ordering guaranteed.

**A call that measured nothing no longer scores "excellent".** When no RTCP
round completes, Asterisk leaves the Media Experience Score at one of two
constants: `0.0`, which was already rejected, or `88.087887`, which reads as
toll quality. Four no-RTCP legs proved the split — one graded `unknown`, three
graded `excellent`, decided purely by which constant landed in the field. Both
are now recognised for what they are.

**A demoted call explains itself.** Receive loss between 0.5% and 3.0% moved the
quality label and recorded no reason at all: `quality: "good", reasons: [],
notify: false`. The label said something was wrong and every field that could
say what was empty. It happened twice, both on wake-ups — the one call kind
nobody is awake to notice. The alerting thresholds are unchanged; only the
explanation is new.

**An abandoned call reaches the ledger.** Three genuine room-to-room calls rang
and were abandoned before answer, and not one produced a record, because a leg
with no RTP jumped straight past the write. Silence in a quality ledger has to
mean "nothing happened", and here it meant "three calls happened and nothing was
written". Those legs now record what is actually known — who, which leg, how far
it got, why it ended — and invent no metrics. Transfers, likewise, were one of
three contexts with no hangup hook, so the path a caller takes when a call is
going badly enough to hand off was the path with no record of it.

**`codec` reports the codec.** It carried Asterisk's internal read format, and
so named codecs the configuration forbids: `ulaw` is the only allowed format on
every endpoint and the trunk, yet three records said `slin` and two rows from
the same handset 87 seconds apart disagreed with each other. That field was
really reporting transcoding for a recording AGI — worth knowing, and now kept
under its own name.

**Names that asserted false relationships are gone.** `jitter_rx_max_ms` read as
the maximum of `jitter_rx_ms` and was *smaller* than it in 22 of 28 records, by
as much as 52x; they are different quantities. Both are renamed for their real
provenance, and the peak — which does behave like a physical measurement, 0.38
ms on the wired gateway against 58.25 ms on the WiFi cordless — is now published
to Home Assistant as well. `rx_octets` and `tx_octets`, null in 100% of records
because no Asterisk 20 channel function supplies them, are omitted rather than
advertised. Every record now carries a schema version, so a reader is told its
shape instead of inferring it from a missing key.

**And the log stops filling with warnings about it.** Reading any
`CHANNEL(rtcp,…)` field on a channel that never negotiated media logs two
warnings; the guard that skips those legs was correct but ran *after* the reads
it existed to avoid, so it silenced nothing. The media check now comes first.
(It did not stop them — the calling leg has negotiated audio even when nobody
answers, so the warnings continued until 0.83.0 gated on whether the call was
answered.)

## 0.76.0

Four smaller dialplan repairs, and a guard that would have caught the last one.

**A long misdial now explains itself.** Dialling a bare 10-digit number matches
no outbound pattern (direct mode routes only `_1NXXNXXXXXX`), so it fell to the
room test, failed, and produced a fast busy identical to a trunk failure or a
dead network. A real caller hit this on 2026-09-01 and redialled 77 seconds
later, having learned nothing. Dials of seven digits or more now hear "that
number needs a one in front"; a short misdial still gets a plain busy, because a
mis-typed extension is a different mistake.

**Inbound calls take one path instead of two.** `[from-trunk]` carried two
byte-identical `Dial` blocks — one for a call with a DID, one without — so a
change to inbound ringing had to be made twice, and a change made once applied to
only half of inbound calls, silently, depending on what the provider sent. They
are now one path, and the dialled number rides along as `__SW_DID` for the call
record and any future per-DID branch.

**Generated files are dated.** An audit pulled `extensions.conf` out of the
container and reasoned about six days of logs against it, with no way to tell the
file had been regenerated twice inside that window. Line one now carries the
generation time, so "is this the dialplan that produced these logs?" is
answerable instead of assumed.

**The docs stop recommending a code that is taken.** `clock_ext: 47` was offered
as a way to avoid the `41`/`411` inter-digit pause. `47` is now the voice
assistant, and a collided feature code is skipped with a log line rather than an
error — so following that advice would have silently disabled one of the two.

**And a guard for the class:** every `Playback(switchboard/…)` in the generated
dialplan must exist as a shipped `.wav`. A Playback of a missing file is a silent
no-op — Asterisk warns and carries on, and the caller simply hears nothing where
the explanation should be. The new misdial prompt was generated at 8 kHz mono to
match the existing prompts, and the guard was verified by pointing a Playback at
a file that does not exist and watching the build fail.

## 0.75.0

Every call in `[rooms]` now says what kind of call it is.

`[rooms]` hosts six distinct things — room-to-room dialling, outbound PSTN, the
talking clock, paging, the emergency numbers and the toll-fraud blocks — and all
of them hang up in `[rooms]`, so all of them were filed as `tag=rooms`. An audit
found that **none of the four records tagged "rooms" was a room-to-room call**,
so any per-kind quality trend drawn from that field was wrong.

The clock, the page, the outbound rule and the five blocked patterns now stamp
their own kind. What is guarded is the *invariant*, not today's list: every
non-`h` extension in `[rooms]` must either stamp `SW_TAG` or hand off to a
context that carries its own. A feature code added later without a tag fails the
build rather than silently joining the `rooms` bucket.

**Writing that invariant immediately found a live collision.** The room-to-room
tag was `room`, and the hangup extension's fallback is the context name `rooms` —
so one character separated "a real room-to-room call" from "we could not classify
this", and any `startswith` downstream merged the two. It is now `room-to-room`,
and prefix collisions within a tag namespace are a test failure. No ledger rows
carried the old value, so nothing is orphaned.

One deliberate behaviour change: tagging the page as `page` puts it in
`PLAYBACK_TAGS`, which stops a handset-dialled page from raising call-quality
notifications, driving `sensor.switchboard_last_call`, and counting as a
conversation in the device-health poller. That is the correct classification — a
page is a broadcast, not a call — but it is a change, not a relabel.

5 mutants applied, 5 killed. The first run reported three of them as "did not
land" because the runner's landing check was inverted; it was corrected before
the results were believed.

## 0.74.0

**Hotfix.** v0.70.0's wake-up repair was inert on this system, and would have
escalated every *answered* wake-up.

`/share/switchboard` is created by the config generator running as root, and its
files landed root-owned `0644`. The wake-up delivery AGI runs as `asterisk`. So
`delivery.record(ext, "wakeup", "answered")` — the ground truth the whole v0.70.0
join rests on — failed with `EACCES` on every single write, and `record()` caught
the error and returned as though it had succeeded.

The consequence was not a missing feature. It was an actively wrong one: the
reconciler asks *"was an `answered` record written?"*, the answer was always no,
so a wake-up somebody picked up looked identical to one that rang out. Every
answered wake-up would have been rung a **second** time and then escalated with a
critical, Do-Not-Disturb-bypassing push telling the owner nobody had answered.

Three changes, because one would not have been enough:

- **The directory is `02775`, setgid, `asterisk`-owned, and existing files are
  migrated to `0664`.** Two processes append here — the scheduler as root and the
  AGI as `asterisk` — and whichever creates a file decides whether the other can
  write it. That is the root cause.
- **`record()` returns whether it actually wrote.** Best-effort telemetry must
  never fail the delivery it describes, but "best-effort" must not mean
  "indistinguishable from success".
- **The reconciler refuses to judge a ring it could not have measured.** If the
  ledger is not writable, no `answered` record *could* exist, so the absence of
  one carries no information. A missing instrument is not a measurement, and
  escalating on one is worse than not escalating at all. It now says so loudly
  and records `unjudgeable` instead.

Found by running the AGI's own write **as the `asterisk` user inside the running
container** — `os.access(W_OK)` returned False and the probe row never landed,
while `record()` reported success. A green test suite could not have found this:
the tests write to a temp path owned by the test user.

4 mutants applied, 4 killed — including re-arming the escalation on an unwritable
ledger, and making `is_writable()` return True unconditionally. That second one
initially SURVIVED because every test stubbed the probe; a test that exercises the
real function against a genuinely unwritable path was added to kill it.

## 0.73.0

Two emergency-dialling defects, both live, both closed.

**On a trunk-less install there was no 911 at all.** The 911 and 933 extensions
lived inside `render_outbound_rules`, which is called only when the trunk is
enabled. With the trunk off — the default — `exten = 911` was never emitted: an
emergency dial fell through `_X.`, failed the room test and landed on
Congestion. A fast busy, indistinguishable from a misdial. The spoken "this
system cannot carry emergency calls, use a mobile" notice, the entire reason the
block exists, had never once played on such an install.

**933 dialled 33 out the trunk.** 933 is the FCC's designated number for testing
a 911 setup *without* engaging dispatch — exactly what a careful owner dials to
check their emergency path. It was matched only in the direct-dial branch. In
prefix mode it fell to `_9.`, which strips the prefix and dials the remainder,
placing a real PSTN call to "33". That is the identical shape to the 911 → "11"
bug this file's own comment records fixing; it was simply left behind on the
sibling number.

Both are now emitted by `render_emergency_notices()`, unconditionally and ahead
of the outbound rules, with the prefixed variants (`9911`, `9933`) added
alongside in prefix mode. Each is stamped `SW_TAG=emergency` — a distinct tag
rather than `blocked`, because a 911 attempt on a PBX with no E911 is the most
important call kind on this system and filing it beside a 1-900 dial makes it
unfindable in the ledger.

Verified across all three real configurations (trunk disabled, prefix mode,
direct dial): each number answered exactly once, prefixed forms only where a
prefix exists, and the emergency extensions ordered ahead of the outbound
catch-all. 5 mutants applied, 5 killed — including putting the notices back
behind the trunk gate and removing the prefixed 933.

**This does not make 911 work.** The system still cannot carry an emergency call
and still tells you so; what changes is that it now tells you in every
configuration, and stops placing a wrong call when you test it. Whether the
notice is reachable from the eight antique phones depends on the Grandstream
gateway's own dial plan, which is not in this repo — dial 911 from a wired
handset, not the cordless, to find out.

## 0.72.0

The heartbeat now describes the cycle it actually ran in.

Six audit findings, one record. Reading the live file, nobody could tell restart
convergence from an outage, learn *which* phone was missing from an 8-of-10 row,
or trust the cadence it reported.

**It reported a cadence it was not honouring.** `interval_s` always said the
configured poll interval, including on warm-up cycles where the loop sleeps
`WARMUP_DELAY`. A reader reconstructing a timeline was told 300 s while the rows
were 15 s apart — which is exactly how a 90-second restart convergence reads as a
half-hour fault. Records now carry the cadence they will honour, plus `settled`
and `phase`, and a `since_prev_s` **measured** from the monotonic clock (so an
NTP step cannot produce a negative gap) rather than assumed.

**It counted against a denominator that could never be met.** `total` is every
configured room, which includes an extension that has never registered in the
lifetime of this system — so a completely healthy fleet reported "9 of 10"
forever, and a reader had no way to distinguish that steady 9/10 from a genuine
one-phone outage. Records now carry `expected` (registered, or measured at some
point by this process) alongside `total`. Both, permanently: you need the pair to
tell a converging fleet from a healthy one. The `measured_before` term is
load-bearing — a cordless that drops off WiFi stays in the denominator, so an
outage reads 8 of 9 rather than shrinking the target and reading as full health.

**It said one phone was missing and refused to say which.** `wired_down` omits
the cordless, so the four 8/10 rows in the live file carried `wired_down: []`.
Records now carry `down`, naming every endpoint that should be up and is not —
excluding the never-registered one, which is absent by nature rather than down.

**The fleet max hid the wired ports.** `worst_rtt_ms` is a max across the fleet,
and on this plant that is almost always the WiFi cordless in power-save (~266 ms
idle) — which says nothing about the eight wired ports sitting at 2.5 ms. The
wired median, max and count now ride along.

**The poller's own first cycle says so** (`poller_started`), which is precisely
the set of rows that carry `ami: unreachable` after a restart. That join used to
be done by hand against timestamps.

8 mutants applied, 8 killed — including the two live defects (the bare
`_poll_interval()` and the wired-only `down` list) and both denominator
regressions. 389 tests pass.

## 0.71.0

A security warning you could not silence by complying with it.

Both console services printed "UNAUTHENTICATED on the LAN" unconditionally. The
operator console printed it **two lines after reading `console_bind`** — so
setting `console_bind` to `127.0.0.1`, which is exactly what the notice tells you
to do, did not stop it appearing. The web terminal was worse: its notice was
gated on whether any users were configured, and `BIND` was not resolved until
eight lines *below* the notice that claimed to know the exposure.

A warning that fires when its own remedy is already in place is not a warning. It
teaches the reader to skip the channel that carries the real ones — and this
channel also carries the trunk-registration failures and the missed wake-ups.

Both now decide on the bind. A loopback bind logs an INFO line stating what is
still reachable rather than claiming safety: the add-on runs with host
networking, so `127.0.0.1` is the *Home Assistant host's* loopback, and the web
terminal bridges to the console and may itself be on the LAN.

The guard is a POSIX `case` matching all of `127/8` — a bind of `127.0.1.1` is
just as unreachable from the LAN as `127.0.0.1` — with an empty or unset read
falling through to "not loopback", so the failure direction is a warning nobody
needed rather than silence on an exposed console.

The tests **execute** the shipped guard under `sh` against a table of eleven
addresses rather than grepping for its source text: a source scan proves the
characters are present, but only execution proves `127.*` covers `127.0.1.1`. 5
mutants applied, 5 killed — including narrowing the pattern to a literal, and
moving the web terminal's bind resolution back below its notice.

Closes five audit findings. Log text only; no service behaviour changes.

## 0.70.0

A wake-up call that nobody answers now rings again, and then makes a sound
somewhere else.

A six-day log audit found the alarm clock failed three times: on 2026-09-02 it
answered and played **zero audio**, and on 09-03 06:18 and 09-04 06:12 it rang
out unanswered. Every ledger, sensor and notification path read healthy through
all three. On one of those mornings the user noticed and hand-set a replacement
alarm thirteen seconds later; on the other, nothing followed at all.

The cause was a mistaken definition of delivery. `originate_wakeup` returns true
the instant the PBX *accepts* the request — not when the phone rings, and
certainly not when anyone picks up. The scheduler treated that as success: it
wrote `ring-queued` and immediately consumed the wake-up, so a ring-out and a
wake-up that actually woke somebody produced byte-identical records and the alarm
was gone either way.

The answer was always knowable and never recorded. `[wakeup-deliver]` runs only
after the leg is answered, so reaching it *is* the answer. It now writes that
down, and the scheduler joins the two:

- unanswered after `wakeup_retry_seconds` (default 90) → **the phone rings again**;
- unanswered after the second ring → recorded `undelivered` and pushed to
  `wakeup_push_target` (default `mobile_app_iphone`) as a **critical** alert that
  sounds through Do Not Disturb.

The second ring comes first deliberately. The phone is the loudest thing in the
room and it is the device that was meant to wake you; the push is the fallback for
when the handset itself is the problem.

**`delivery-outcomes.jsonl` finally has a reader.** The v0.67.0 design was written
down — "a ring-queued record with no matching call record IS the no-answer
signal" — and then computed by nobody; a grep for it found only writers. The
2026-09-04 ring-out was sitting correctly recorded in that file and raised
nothing. `delivery.outcomes_since()` performs the join.

**A new audible path.** `ha_client.notify()` posts to
`persistent_notification.create` — a silent badge in Home Assistant's bell menu.
A grep of this repo for `mobile_app` returned nothing: the phone system had no
way to make a noise on a phone. `ha_client.push()` adds one, deliberately
separate from the drawer card and not routed through the service allow-list.

Also: a test now fails the build when a config option is read by a run script but
never exported. That fourth edit is this project's most-repeated footgun, and unit
tests structurally cannot catch it because they set the environment directly.

7 mutants applied to the reconciliation and the join, 7 killed. 382 tests pass.

## 0.69.3

Multi-turn context was listed as a future item. It is not one — Home Assistant's
built-in agent cannot do it, so the note has been corrected to say so.

v0.69.0 shipped with "no conversation_id is threaded, so HA cannot ask a
follow-up question; multi-turn context is a deliberate v2 item". That framing was
wrong in a way worth fixing, because it implied the capability was one release
away. Measured against this Home Assistant: `continue_conversation` returns
**false** for every ambiguous utterance tried — "what is the temperature", "turn
on the lights", "is the light on", "what is the humidity" — and a second turn
sent WITH the previous turn's `conversation_id` is matched as a fresh
independent sentence rather than as a continuation.

The built-in agent is a one-shot sentence matcher, not a dialogue manager. It
never asks "which light?"; an ambiguous command simply fails. Threading a
conversation id would therefore change nothing, and the re-prompt-and-retry shape
the phone flow already uses is the only shape this agent supports.

Documentation only; no behaviour change.

## 0.69.2

Documentation for the voice assistant, corrected against how the system actually
behaves.

**Who can reach it.** The previous text left this to inference. Dial `47` is
reachable by anyone who can pick up a house phone — and *not* by an outside
caller, for two independent reasons that are worth stating rather than assuming:
the inbound trunk `Dial` uses `r` plus a `b()` pre-dial handler (the
outside-line ring) and never `t`/`T`, so no in-call DTMF transfer is armed for
the outside party; and transfers are confined by `__TRANSFER_CONTEXT` to
`[internal-xfer]`, which contains only room extensions and `0` — no feature
codes at all.

**What the exposure list really is.** It is the security boundary, so the section
now says plainly that a garage door or lock does not belong on it, and that an
entity which silences an alarm deserves the same treatment even though it
actuates nothing.

**Duplicate names break commands.** Documented the `switch_as_x` trap: Home
Assistant generates a `light.*` wrapper from a `switch.*`, so one physical device
gets two entity IDs with the identical spoken name. Expose the light, not the
switch.

**Phrasings.** The built-in agent is a fixed-sentence matcher, not a language
model, and the difference shows: "is the front door motion on" works where "is
there motion at the front door" does not. Added a table of forms that work.

**Temperature needs a room.** A bare "what is the temperature" cannot resolve
when more than one thermostat is exposed — a smart speaker infers the room it
sits in, a phone call carries none. This also requires the thermostats to have an
area assigned at all, which is easy to miss.

## 0.69.1

The voice assistant answered nothing. Fixed.

`ha_client.converse()` was written against the raw REST convention
(`http://<ha>:8123/api/services/...`), but `_request()` prepends a base that
already ends in `/api` (`http://supervisor/core/api`). The path therefore
resolved to `.../core/api/api/services/conversation/process` and returned **404
on every request from inside the add-on container** — the only place it runs.
Every other call in the module already used the right convention; this one call
was the outlier.

It passed every check beforehand because both the unit test and a manual `curl`
from a laptop use the *other* convention, where the `/api` prefix is correct. The
add-on booted clean, the dialplan was right, the AGI was executable, piper spoke
and whisper listened — and the assistant still could not have answered a single
question.

The replacement test asserts a module-wide invariant rather than one call's
string: it reads every `_request()` path out of the source and requires that none
begins with `/api`. A per-call assertion cannot catch this class of bug, because
it only repeats whichever string the author chose. Mutation-verified against the
original defect and against the same mistake injected into two other call sites.

## 0.69.0

A phone can now talk to Home Assistant's voice assistant, with nothing on the
path leaving the machine. **Off by default** — set `assistant_enabled: true`.

Dial `47` (configurable via `assistant_ext`), say a command or a question in
plain language, and hear the answer. It re-asks "anything else?" after each
reply and hangs up on "goodbye", "cancel", "never mind", "that's all" or
"thanks".

The local part is the point. This add-on already ships a speech recognizer and
a voice, so the flow reuses both: its own whisper transcribes the utterance,
the *text* goes to Home Assistant's built-in `conversation.home_assistant`
agent, and its own piper speaks the reply. No cloud speech-to-text, no cloud
text-to-speech, no cloud conversation agent — an internet outage does not
affect it. This is deliberately not a Wyoming voice satellite: streaming raw
audio to Home Assistant would put a second recognizer and a second voice in a
path that already has both, and would hold an audio stream open per call.

Ending the call is matched against the whole utterance rather than by substring.
"stop the music" and "cancel my seven a.m. wake-up" both contain a terminator
word and are treated as commands; a goodbye is recognized only when every word
is a terminator or filler around one.

The loop is bounded at five recordings and gives up after two consecutive
silent turns, so an off-hook handset next to a television cannot hold a channel
and a recognizer slot open.

Speech recognition is biased toward the live area and light names, which
improves short commands; the bias is a decoding hint, not a restriction, and it
degrades to a plain command vocabulary when Home Assistant is unreachable. An
unreachable Home Assistant produces a spoken apology rather than dead air.

Unlike the other feature codes, a dial-code collision disables this one
outright. Nothing else routes into the context, so emitting it without a dial
code would leave unreachable dialplan that still reads as a working feature.

Note that the conversation agent can only act on entities exposed to Assist
(*Settings → Voice assistants → Expose*). Until something is exposed, every
command is answered "Sorry, I am not aware of any device called …". That, and
the fact that exposing an entity makes it reachable from every phone in the
house, is why the option ships off.

## 0.68.0

A call's recorded kind is no longer just the context it hung up in.

`[rooms]` hosts several distinct call types — room-to-room dialling, outbound
PSTN via the dial prefix, the talking clock and paging, plus any operator session
the operator routes on to the clock or page — and all of them hang up in
`[rooms]`, so all of them were filed as `tag=rooms`. An audit found that
**none of the four records tagged "rooms" was actually a room-to-room call**:
they were two outbound PSTN calls, an operator session and a paging leg. Any
per-type quality trend drawn from that field was wrong.

A context may now stamp `SW_TAG` to declare what kind of call it really is. The
hangup extension resolves it with the context name as the fallback, so a context
that stamps nothing behaves exactly as before, and the value is filtered to plain
letters and a dash because it reaches a shell argument.

Room-to-room dialling stamps `room`, before the `Dial`, so a hangup part-way
through still carries it.


## 0.67.0

A wake-up that rings out no longer vanishes.

The QoS ledger is written from the dialplan's hangup extension, so it can only
ever describe a leg that **answered**. The 06:18 wake-up on 2026-09-03 rang
extension 19 and produced no record of any kind — `ring queued=True`,
`Called 19`, `is ringing`, and then nothing at all for 98 minutes. Nothing
distinguished *"the phone never rang"* from *"the user ignored it"*, on an alarm
clock.

Every wake-up attempt now writes to `/share/switchboard/delivery-outcomes.jsonl`,
the same file and shape the announce path already used — the alarm clock and
announcements fail in the same ways and should be readable together:

| outcome | meaning |
|---|---|
| `ring-queued` | originated, with the scheduled time and ring window |
| `deferred` | the room was not idle at its appointed minute, with the state |
| `originate-refused` | AMI accepted the connection but refused the Originate |
| `originate-error` | the Originate raised |

A `ring-queued` record with no matching call record **is** the no-answer signal,
and both now live where they can be read together. A deferral was previously
only a line in a container log that carries no timestamps.

The writer moved to a shared `delivery` module so the scheduler and the web UI
cannot drift apart. Telemetry is best-effort throughout: an alarm clock must
never fail to ring because its record could not be written.


## 0.66.0

An alert that lapses is no longer reported as a recovery.

`classify_cordless` flags a poor call only while it sits inside `mos_window`, so
the level returns to `ok` on its own once the bad call is old enough — with
nothing new observed. That was being announced as **"Cordless recovered — back to
normal."** Live on 2026-09-01, a `cordless degraded: last call quality poor` was
followed immediately by `cordless recovered: recovered`, with no call in between.

A recovery notification is an affirmative claim about the present, and an
operator who sees one reasonably believes something was re-checked. Nothing was.
This is the frozen-sensor pattern wearing different clothes: silence would have
been more honest, and saying which of the two actually happened is better still.

`health_transition()` now takes `fresh_evidence` and returns `stale-clear` when
an alert lapses without new measurement. The cordless poller identifies the call
its MOS verdict rests on by that call's **end time**, so it can tell "a newer
call was measured" from "the same old call finally aged out". The notification
says so plainly and tells the reader to treat the state as unknown until the next
call.

The default stays `recovered`, so any caller that cannot judge freshness behaves
exactly as before.


## 0.65.0

The heartbeat now reports what the poller slept through.

On 2026-09-01 all eight wired extensions went Unreachable from 01:00:07 to
01:02:06 MST. The heartbeat records at 07:58:47Z and 08:03:47Z bracket that
outage and **both read `reachable: 9`** — the surface built to catch exactly this
published an unbroken all-clear across it. A 300-second point-sample has a duty
cycle near 0.3%: proving the poller is alive says nothing about the 299 seconds
it was not looking. **Poller liveness is not fleet coverage.**

Asterisk wrote every transition down as it happened, so the poller does not need
to have been awake — it only needs to read what it slept through. Each cycle now
advances a byte watermark over the forensic log and reports any endpoint
reachability transition it finds:

    "transitions": [{"ext": "13", "state": "Unreachable"}, ...],
    "went_unreachable": ["13"]

A quiet cycle omits both keys entirely, so their presence is itself the signal.
The watermark starts at the log's current size, so a fresh process does not
replay history as though it just happened, and a trimmed log (the 32 MB cap)
resets rather than going backwards forever.

This costs nothing: no AMI event subscription, no change to any poll interval,
and a missing or unreadable log yields an empty list rather than breaking the
poll that produces it.


## 0.64.0

The `/share` call mirror now carries the whole record.

It shipped as a curated 11-field subset of the ledger's 32 — "enough to confirm
it ran and see the verdict." That turned out to be the wrong shape for the job.
`/data` cannot be read from outside the container, so this file is the **only**
view any audit gets, and on a surface like that absence reads as loss: an audit
correctly observed 11 fields and reasonably concluded the other 21 were being
discarded before the record was written. They were not — they were in the ledger
it could not see.

A partial mirror of a durable record is not a smaller truth, it is a different
claim. At ~20 calls a day the full record costs a few hundred bytes each against
a 4 MB cap, so there is no reason to editorialise. `loss_rx_pct`, `jitter_rx_ms`,
`rtt_max_ms`, `rtt_stdev_ms`, `mes_rx`/`mes_tx`, `hcause`, `chan`, `reasons` and
the rest are now visible where they can actually be read.


## 0.63.2

The unsampled-RTT null now covers the whole family.

v0.60.0 published `null` instead of `0.0` when no RTCP round completed — but only
for `rtt_ms` and rx jitter. A live record proved the gap:

    {"rtt_ms": null, "rtt_mean_ms": 0.0, "rtt_samples": "none", "dur": 0}

`rtt_mean_ms` still read `0.0` on the same leg, so a consumer averaging the mean
saw a flawless 0 ms call. Half a fix is arguably worse than none here, because the
one nulled field implies the others were checked.

`rtt_mean_ms`, `rtt_min_ms`, `rtt_max_ms` and `rtt_stdev_ms` are now nulled with
`rtt_ms` whenever sampling resolves to `none`.

The test fixture was the reason this shipped incomplete: it omitted `normdevrtt`
and `minrtt` entirely, so they were `None` for the wrong reason and two mutants
survived undetected. It now passes the literal `"0.000000"` those fields actually
arrive as, matching the live record.


## 0.63.1

The backup hook now flushes the `/share` mirrors too.

`/share/switchboard` holds everything this add-on writes that can actually be
read from outside the container — the forensic Asterisk log, the heartbeat, the
callqos outcomes, the delivery outcomes. The Supervisor archives that folder at a
**different point** in the backup than the app image, so until now they were the
only Switchboard files copied with no flush barrier at all.

They are mirrors rather than sources of truth — the authoritative ledger lives
under `/data/state` and was already quiesced — but they are also the copies an
audit actually reads, and flushing them costs a handful of fsyncs on files
appended a few times an hour.


## 0.63.0

The wake-up scene fires on answer, before anything is spoken.

The delivery AGI ran only *after* the greeting and the time announcement, so
hanging up during either meant the configured scene never fired at all — and
hanging up is exactly what someone does once a wake-up call has already woken
them. Live evidence: **the scene fired on 1 of 3 delivered wake-ups**, with two
legs dying at dialplan steps 5 and 6.

The audio is dismissible. The scene is a real-world effect, arguably the part
that does the waking, and gating the least dismissible action behind the most
dismissible one had it backwards.

The AGI now takes a mode: `scene` fires the scene and returns, `speak` does the
weather and calendar only. `[wakeup-deliver]` calls it twice — the scene right
after `Answer()`, the spoken extras after the time, where they belong in the
narration. A bare call with no argument still does both, so an older dialplan
that has not been regenerated does not silently lose its scene.

`SW_STAGE=scene` marks the new step, so a hangup during it is attributable.


## 0.62.0

Announcements are capped, deduplicated, and honest about what they measure.

**A runaway announcement is refused, not truncated.** Four live announcements ran
66–72 s each on the cordless, roughly every 15 minutes. An announcement that long
holds the handset off-hook, so an inbound call arriving during one lands as call
waiting instead of a normal ring. Anything over 90 s is now refused with a named
outcome rather than played — and refused rather than clipped, because silently
truncating an announcement is the failure mode the audit could not rule out, and
audio that stops mid-sentence with no record is worse than a refusal that says so.

An unmeasurable clip is **allowed through**. Failing closed here would silence
alerts, which is the worse error.

**Identical repeats are suppressed.** Three of those four announcements were
bit-identical — `billsec=72`, `rxcount=3626` — from three *different* files,
because every render gets a fresh uuid, so the same payload looked like three
different ones. Rendered audio is now hashed, and an identical payload to the
same extension inside 5 minutes is suppressed and recorded. The window refreshes
on every attempt, so a producer retrying every 30 s cannot walk past it.

**A note where someone would trip over it.** On announce legs `jitter_rx_ms` is
the degenerate constant `0.019875 s` in 7 of 7 observed records, across durations
from 5 s to 72 s — pinned a hair under the 20 ms ulaw packet interval, i.e. the
estimator is not converging rather than measuring. A receive-jitter threshold
would read permanently green while measuring nothing, which is worse than no
check at all. `jitter_tx_ms` does vary and is the usable direction. Nothing
thresholds on jitter today; the note exists so that stays a decision rather than
an accident.


## 0.61.0

A delivery that never became a call now leaves a record.

The QoS ledger is written from the dialplan's hangup extension, so it can only
ever describe legs that **answered**. Everything upstream was invisible: an
Originate refused for want of a contact, a handset that rang and was never picked
up, an AMI error. One audit window held three refused Originates and a wake-up
that rang 60 s unanswered, and not one produced a ledger row, a sensor, or
anything an operator would read — nothing distinguished *"the phone never rang"*
from *"the user ignored it."*

That matters most for the alarm clock. A wake-up that silently fails is the
defect most likely to be noticed at 7 a.m., by which point the record that would
explain it does not exist.

**Announcements now pre-flight the contact.** An Originate to an endpoint with no
contact cannot create a channel — Asterisk logs `Could not create dialog to
invalid URI` and stops — and with no channel there is no dialplan, so no
`SW_STAGE`, no `rtpqos` and no ledger row. The handler now checks the device
state first, skips the doomed Originate, and records the outcome. `device_unreachable()`
fails **open** on an unreadable state, the same direction as the busy guard: a
failed state read must never silence an alarm.

Outcomes land in `/share/switchboard/delivery-outcomes.jsonl` alongside the other
readable records, distinguishing `unreachable`, `skipped-busy`,
`originate-error` and `originate-refused`.


## 0.60.1

Heartbeat field names corrected.

v0.60.0's heartbeat read `summ.get("expected")` and `summ.get("worst_rtt")`.
`summarize()` produces neither — the keys are `total` and `worst_rtt_ms` — so
both fields wrote `null` on every cycle. The live file exposed it within one
poll of deploying.

The unit test could not have caught it: it passed a **hand-made** summary dict
using the same invented keys, so it confirmed the mistake rather than finding it.
The test now builds its input with the real `summarize()`, and reintroducing
either wrong key fails the suite.

The record also gains `worst_ext`, so a reader can see *which* phone is the
slowest without cross-referencing another surface.


## 0.60.0

Silence is now distinguishable from death, and the call record says what it
measured rather than implying it.

**A heartbeat for the forensic log.** The `/share` Asterisk log went 19 h 42 m
with no entry while the PBX was perfectly healthy: steady-state contact refreshes
do not log, only initial registration does, so a quiet system and a wedged
Asterisk produce byte-identical output — none. rtpmon now appends a dated record
to `/share/switchboard/heartbeat.jsonl` **every cycle**, including cycles where
AMI was unreachable and nothing else published. Silence in *that* file means the
poller stopped.

The same record carries the trunk's registration state, which previously had **no
timestamped history on any surface** — it lived only in a pushed HA sensor with
no history, which freezes at its last value if the add-on dies. The trunk is the
outside line. (It is not an emergency path: this PBX has no E911 service, and 911
is answered locally with a spoken notice, never dialled out the trunk.)

An AMI-down cycle reports `reachable: null`, never `0`: no phones measured is not
the same as no phones up.

**The call record now shows the distribution, not one draw.** `--rtt` is the LAST
RTCP round. One live announce reported `rtt=0.007675` against
`maxrtt=0.146652` — a **19× spread** — so a threshold alarm on "the call's RTT"
was reading a single arbitrary sample while `rtt_samples` simultaneously
certified the leg as well-sampled. Records now carry `rtt_mean_ms` and
`rtt_min_ms` from Asterisk's own running mean and floor.

**Zero is no longer published as a measurement.** When no RTCP round completes,
Asterisk reports rtt, rxjitter, rxmes and txmes as `0.000000` *together* — four
fields exactly zero at once, a combination no real call produces. `_credible()`
already nulled the MES pair, but a 0 ms RTT and 0 ms jitter read as a flawless
call. Those now publish `null`.

**callqos leaves proof it ran.** The dialplan launches it as
`TrySystem(... --detach ... &)`; the trailing `&` makes the shell exit 0 at once,
so the dialplan proves only that the process *started* — never that it parsed its
arguments, scored the call, or wrote anything. An audit found 13 of 13 log hits
were invocations and **zero** were output from it. It now mirrors a compact
outcome to `/share/switchboard/callqos-outcomes.jsonl`.

**A refuted baseline, corrected.** The "~4.5 minute GXW re-registration window"
was folklore. Measured off the forensic log: `Asterisk Ready.` 20:31:27 → 8/8
Reachable 20:32:17 = **50 seconds**, with a second boot bounded at ≤67 s. The
grace period deliberately stays at 360 s — the measurement is n=2 and too short
resurrects the false-alarm storm it exists to stop — but it is now a documented
5.4× margin rather than a guess.

Also: the backup pre-hook self-checks that both hook paths exist and are
executable, because a hook the Supervisor cannot exec fails at backup time, not
build time, and fails silently.


## 0.59.0

The call record can now be trusted, and the Asterisk log can finally be read.

**A readable copy of the Asterisk log.** `/data/state/asterisk.log` is the durable
forensic log and belongs where it is — `/data` survives even if `/share` is
unmounted. But it could not be **read**: the container shell is blocked by
protection mode, backups are encrypted, and the add-on API returns 403 on every
path. A log written specifically for post-incident forensics was unreachable at
exactly the moment it was wanted.

A second channel now writes `/share/switchboard/asterisk.log`, readable from the
host side. It also carries `verbose`, which the `/data` copy omits on purpose:
NOTICE/WARNING/ERROR already reach the container log with timestamps, but
`ast_verbose` output — the `-- Executing [...]` dialplan trace, i.e. what a call
actually *did* — does not. **0 of 3438 container-log lines** in one audit window
carried a timestamp at all, so no add-on event could be placed in time or
correlated with the host. A file channel stamps every line.

Verbose is affordable here only because v0.56.0 turned off `displayconnects`, which
was 89.4% of the log. It is capped at 32 MB and trimmed at start regardless.

**Statistically empty measurements are now labelled.** `rtt=0.005538` with
`stdev=0.000000` and `maxrtt` equal to `rtt` is a *one-RTCP-round* reading — it
reached the ledger beside an ordinary `rxmes=82.5`, indistinguishable from a
well-sampled leg by any field the record carried, and every mean and percentile
was averaging it in at full weight. Records now carry `rtt_samples`:
`multi` / `single` / `none`, derived from fields already in hand. Asterisk exposes
no RTCP report count, and inventing a `CHANNEL(rtcp,...)` name that does not exist
is the v0.48.0 `rxoctetcount` mistake — four WARNINGs per call and a field null in
100% of records.

**Scripted legs record how far they got.** A wake-up delivery cut off before the
greeting was indistinguishable from one that ran to completion: the ledger held
only "ring queued=True" and "answered", while one snoozed wake-up produced three
attempts dying at dialplan steps 6, 5 and 9. `SW_STAGE` is now set at each
milestone and reported from the hangup extension, so a record carries the last
stage reached (`answering` → `greeting` → `time` → `extras` → `repeat` →
`complete`). Announce playback marks `playing` → `complete`.

**One audit finding corrected, not fixed.** It was reported that every wake-up
delivery is "filed under a nonexistent extension 0". It is not: `ext` comes from
the channel name and only falls back to `cid` for a non-numeric endpoint (an
inbound trunk leg, where the cid genuinely is the PSTN caller). `cid=0` appears
only in the human-readable Verbose line. A test now pins both halves of that
behaviour so it cannot be misread again.


## 0.58.1

The backup hooks now leave evidence that they ran.

A backup hook executes via `docker exec`, and an exec's stdout does **not** reach
the container's main log stream — so a hook that only prints is unverifiable from
outside, and a hook that silently never runs looks identical to one that ran
perfectly. Verifying 0.58.0 hit exactly that wall: the backup completed, the
hooks produced no log line, and neither outcome could be distinguished.

Both hooks now append a record to `/share/switchboard/backup-window.jsonl`,
which is readable from the host side unlike `/data`:

    {"phase": "pre",  "ts": "...", "synced_files": 12}
    {"phase": "post", "ts": "..."}

That also closes the gap the post-hook existed for. The Supervisor log shows the
image export starting, but nothing recorded when *this add-on's* state stopped
being copied — so a torn ledger line could never be attributed to a backup
window. Now both edges are on record.

Still unable to fail a backup: an unwritable stamp path is logged and swallowed,
and that path is covered by a test.


## 0.58.0

Backups now flush this add-on's durable state before the Supervisor copies it.

Every backup of Switchboard runs **hot**. An audit of 3975 Supervisor lines
found 18 `Stopping app_` entries and not one of them was Switchboard, and 13 of
16 add-on updates in the same window took no pre-update backup at all. So the
call-quality ledger and the durable Asterisk log at `/data/state/` were being
copied mid-append, with no flush and no fsync barrier.

Taking the add-on **cold** for a backup was rejected deliberately: it would drop
dial tone — including the 911 path — for the ~15 s the image export takes, every
night. A dropped phone line is a worse failure than a torn trailing log line, and
every reader already tolerates the latter (`load_callqos_ts()` and the ledger
readers skip malformed lines by design).

So `backup_pre` does the cheap, safe half instead: fsync every file in the state
directory, then fsync the directory itself so an atomic-replace writer's new name
is durable too, not just its data blocks. `backup_post` marks the closing edge,
because an audit could previously see the image export begin but had no record of
when this add-on's state stopped being copied — which made it impossible to tell
whether a torn ledger line fell inside a backup window.

Neither hook can fail a backup. Every error path is logged and swallowed: a
backup that runs is worth far more than one blocked by a flush that had nothing
to do.


## 0.57.0

Playback legs no longer vouch for themselves, announcements are measurable, and
the PBX stops waiting on Home Assistant to boot.

**A playback leg can no longer confirm a call.** `last_call_mos()` only trusts a
handset-side RTP record if a call-ledger leg lands within 90 s of it. That gate
exists for one reason, stated in its own docstring: HA announce playback leaves
handset records scoring 2.2–2.9, and three false `degraded` episodes fired on
2026-08-05/06 because of them. It worked because playback legs were *absent*
from the ledger — not because it excluded them.

v0.55.0 then added the hangup hook to `wakeup-deliver`, `page` and `announce`.
That was right on its own terms, but it wrote those legs into the ledger, so
they began confirming themselves and quietly restored the bug the gate was
written to close. Two audits saw the result — repeated `cordless degraded: last
call quality poor (MOS 2.2)` against RTCP showing **zero** packet loss, ~20 ms
jitter and Asterisk's own MES ≈ 87/100 — and could not explain it, because the
tempting `rxmes/40` arithmetic is refuted by other calls in the same window. The
2.2 was never Asterisk's number at all: it is the handset's own score for a
playback leg. `load_callqos_ts()` now filters on tag, so the gate no longer
depends on an accident of ledger coverage.

**Announcements are measurable.** An announcement was Originated straight to
`Application: Playback`, which never enters the dialplan — so it had no `h`
extension and `switchboard-rtpqos` was unreachable *by construction*. Two audit
windows found 23 and then 18 announce playbacks and not one quality record: an
announcement that was clipped, dropped mid-play or never delivered looked
exactly like one that played in full. That is the failure this handset is most
prone to, because its WiFi radio parks between calls.

Announcements now originate into a thin `[switchboard-announce-play]` context
that plays the clip and hangs up, so the existing hook yields a hangup cause, a
billsec and a QoS record. The tag stays `announce` — deliberately, so it remains
in `PLAYBACK_TAGS` and is recorded without notifying, without moving
`sensor.switchboard_last_call`, and without confirming a call. The clip path now
travels as a dialplan variable, so it is charset-validated (`$`, `{`, `}`, `,`
and whitespace barred) rather than only screened for CR/LF.

**`startup: services`.** The Supervisor default, `application`, held the whole
PBX until Home Assistant Core reported RUNNING — 66.4 s behind the first
services-phase add-on on the 2026-08-25 boot, and unbounded if Core stalls on a
recorder migration over a dirty database. Asterisk, the gateway and the trunk
have no dependency on Core, and dial tone — including the 911 path — should not
queue behind a home-automation server. Safe because the HA-facing pollers
degrade rather than exit when Core is absent: `set_state()` returns `False`
instead of raising, and each poller retries next cycle.

Every change is covered by tests verified against mutants.


## 0.56.0

Health sensors now say how old they are, and the add-on log is readable again.

**A pushed Home Assistant sensor never expires.** During the whole-host power
cut of 2026-08-25 the PBX did not exist for 60 minutes 39 seconds — no
extension could dial, the trunk was gone, the gateway was gone. Home Assistant
history over that hour shows `sensor.switchboard_trunk_health` with exactly two
rows, both `Registered`, and `sensor.switchboard_cordless_health` with three,
all `ok`. No `unavailable`, no `unknown`, no gap marker. Anything reading those
sensors during the outage — a person, a dashboard, an automation — got positive
confirmation that a dead phone system was healthy.

`rollup_is_stale()` already covered one poller dying while another survived to
notice and publish `unknown`. Nothing inside the add-on can cover the add-on
itself being gone: no code is left running to say anything. That is detectable
only from outside, by comparing a timestamp against now — so every health sensor
now carries `measured_at` and `poll_interval_s`, as the link-health rollup and the
wired sensor already did (the per-phone `sensor.switchboard_link_<ext>` sensors
and `sensor.switchboard_last_call` are not stamped):

- `sensor.switchboard_trunk_health`
- `sensor.switchboard_cordless_health`
- `sensor.switchboard_gateway_health`, including its explicit `unknown` path —
  an unstamped `unknown` freezes exactly like an unstamped `ok` once nothing is
  publishing.

To act on it, alert when `now - measured_at` exceeds a small multiple of
`poll_interval_s`. Until something does, a frozen sensor still reads green; the
stamp makes the freeze *detectable*, it does not by itself make it *alarm*.

**AMI connect/disconnect logging is off.** Asterisk defaults
`displayconnects=yes`, which writes a `Manager 'switchboard' logged on/off` pair
for every AMI session. The pollers open one per cycle, so those pairs were
**82.4%** of the add-on log in one audit window and **89.4%** (3076 of 3438
lines) in the next — four of every five lines carrying no information. Two
separate audits each turned on single lines buried in that churn. AMI is
loopback-only with a random per-boot secret and every session is our own
poller, so the connect record has no forensic value here; genuine auth failures
log separately and are unaffected.

Both changes are covered by tests that were verified against mutants — removing
any of the five stamp sites, or the `displayconnects` line, fails the suite.

## 0.55.0

The call-quality ledger now covers every context that carries audio.

- Only four contexts emitted the hangup extension that feeds
  `switchboard-callqos`, so wake-ups, wake-up delivery, paging, announcements
  and the voice menus produced **no record at all**. In one observed window ten
  legs ran and exactly one was logged, and overall the ledger was under-reporting
  activity roughly fivefold, which is why a 3 a.m. wake-up session traced in the
  journal was invisible to it. All six now report.

**Recorded is not the same as alerted.** The three legs the PBX originates to
play something *at* a phone — wake-up delivery, paging, announcements — are
scored and stored honestly, but they never raise a notification and never move
`sensor.switchboard_last_call`:

- Nobody is on the line to act on a real-time popup about a three-second chime.
- They are one-directional **by design** — the PBX talks, the handset mostly
  listens — so the one-way-audio detector, which exists to catch a *broken
  conversation*, would fire on their perfectly normal shape.

Conversations (rooms, operator, directory, outside calls) and the interactive
voice menus (wake-up, lights, status) alert exactly as before: bad audio in a
menu wrecks speech recognition, and the caller feels that immediately.

One path remains unmeasurable and is now documented as such: an announcement
pushed from Home Assistant via `/api/announce` is originated straight into
`Playback` with no dialplan context, so it has no hangup extension to report
from.

## 0.54.0

The 06:00 wake-up on 2026-08-21 played its greeting and the time, then said
nothing about the weather — and the logs recorded nothing about why.

**Why it went quiet.** `api.weather.gov` stalled, the fetch hit its 6-second
timeout, and `weather_report()` returned its human fallback sentence
("Weather is unavailable right now."). The wake-up AGI decided whether to speak
by testing `"unavailable" not in w.lower()` — a control decision hanging on the
exact wording of a spoken sentence — so it dropped the readout **silently**.
Three fixes, one per layer:

- **The wake-up now makes one network request instead of two.** The
  `/points` → forecast-URL lookup is static per location and was cached in a
  module-level dict — useless for the only caller that matters, since the
  wake-up runs as a *fresh AGI process* every morning and always started cold.
  It is now cached on disk, halving both the latency and the exposure to
  exactly the timeout that caused this.
- **The forecast is retried.** NWS is a free public service that intermittently
  stalls, and a wake-up gets one attempt per morning.
- **The decision is truth-valued, not prose.** A new `weather_line()` returns
  `''` when the weather cannot be determined; `weather_report()` keeps the
  spoken fallback for the dial-45 menu. Rewording that sentence can no longer
  change what a sleeping person hears.

**And it will never be silent about being silent again.** Every branch of the
delivery AGI now logs — scene fired or not configured, weather spoken, skipped
for want of a forecast, or skipped because text-to-speech failed (that last
return value was being discarded entirely). The failure that prompted this was
diagnosable only by inference from a 7-second gap in the call log.

## 0.53.1

`worst_rtt_is_partial` shipped in v0.52.0 as dead information, and took the
rollup's icon with it.

- The flag keyed on `unreachable > 0`, which conflates **"dropped out"** with
  **"never there"**. Extension 20 is a configured softphone that never
  registers by design, so it is permanently unreachable — the flag was
  therefore `True` in **100%** of live samples and carried no information at
  all. Worse, it was verified as "working" precisely *because* it read `True`
  with `unreachable_exts: ['20']`, which is the symptom, not the proof.
- The same expression drove the rollup's icon, so
  `sensor.switchboard_link_health` has been showing **`mdi:lan-disconnect` on a
  perfectly healthy fleet** — nine of nine phones up, permanently "disconnected"
  on the dashboard. That one predates the flag.
- Both now key on whether a phone **this process has actually measured** is
  missing from the sample. A phone that has never answered a qualify cannot
  have dropped out, so the softphone stops distorting anything; the cordless,
  which does answer, still raises the flag the moment it disappears — which is
  the case that matters, since losing the slowest phone makes `worst_rtt_ms`
  *improve*.
- The helper degrades deliberately rather than going quiet: given no history it
  falls back to "a registered phone stopped answering". That is strictly
  weaker — a phone that de-registers entirely is indistinguishable from one
  that never registered — and the limit is pinned by test so nobody "fixes" the
  fallback back into flagging the by-design-absent softphone.

## 0.53.0

Three fixes from the 2026-08-22 audit — the first found by watching a real
person fail to use the system.

**"Cancel" now works at the wake-up prompt.**

- The wake-up flow tells the caller "say a new time, **or say cancel**", and the
  parser accepts cancel/clear/remove/delete/never mind/stop/forget — but the
  recognizer was primed with time vocabulary only, so it had no prior for those
  words. On 2026-08-21 at 05:58 someone tried to call off a 06:00 wake-up and
  the transcripts came back **"Campbell."** then **"Campful."** Neither matched,
  both attempts were spent, and the wake-up they were cancelling stayed set.
  The prior now names the word the caller is invited to say. This is the same
  failure the lights menu already documents for "list" ("Left"/"Lift"); the
  lesson simply had not been carried across. A test now pins the contract that
  every word the caller is *told* to say appears in the prior.

**The link-health ledger is readable again.**

- v0.52.0's atomic rewrite copied `switchboard-callqos`'s temp-file idiom but
  dropped the `chmod` that follows it. `mkstemp` creates `0600` owned by the
  writer, and `os.replace` keeps the *temp* file's mode rather than the
  destination's — so `linkhealth.jsonl` silently became root-only `0600` where
  it had been `0664`. Nothing in the shipped image reads it, so nothing broke,
  but `/data/state` is the asterisk-owned directory precisely so non-root
  components can. It is now `0640` (root writes, group `asterisk` reads, no
  world access) — tighter than before, because this ledger has a single writer —
  and a test asserts the mode.

**The sensor you are told to alert on describes its own freshness.**

- v0.51.0 stamped `measured_at`/`poll_interval_s` onto the rollup only, while
  the docs designate `sensor.switchboard_wired_link_health` as the one to graph
  and alert on. A pushed sensor never expires, so an alert built on it could not
  tell a current reading from a frozen one. Both sensors now carry the stamp.

## 0.52.1

- `worst_rtt_is_partial` shipped **dead** in v0.52.0. It was computed,
  unit-tested and mutation-verified in `summarize()` — and never added to the
  attribute payload `_publish()` actually sends, so Home Assistant showed
  nothing. Caught by live verification minutes after the deploy: the sensor
  reported `None` while a phone was demonstrably unreachable. Now wired to the
  publisher, with a test that asserts the **published** attribute rather than
  the computed one, because those are two different things and only the second
  is visible to anyone.

## 0.52.0

Four defects the 2026-08-19 log audit confirmed against 2¼ days of v0.51.0 in
production — including one in v0.51.0 itself.

**A monitor that goes blind now says so.**

- v0.51.0 taught the device-health monitor to reject a stale link-health
  rollup, but it then simply *skipped* the publish — and for a **pushed** Home
  Assistant sensor, not publishing means the last value stands. A monitor that
  had gone blind kept showing green, which is the same fail-open shape the
  staleness check was written to close. It now publishes an explicit `unknown`
  with the reason, and resets its transition state while keeping the alert
  latch so a later recovery still announces itself.

**One-way audio detection no longer trusts a number the code knows is wrong.**

- The gate required a leg to be ≥ 5 s by `billsec` — the very field this
  release corrects elsewhere, because a CDR reset can report 2 s for a leg
  whose packet counters show 75 s (both shapes seen live on 2026-08-08). A
  genuinely long one-way call with a mangled `billsec` was therefore exempt
  from the check that exists to catch it. The gate now takes the max of
  `billsec` and the RTP-derived duration. The two real abandoned-call false
  alarms measured ~1.1 s and ~1.2 s by *both* measures, so they stay
  suppressed. The regression test's old fixture claimed 2,600 received packets
  on a 1-second call — physically impossible, 2,600 packets is 52 seconds of
  audio — and has been replaced with the actual packet counts from the two
  production records.

**The fleet rollup admits when its sample is partial.**

- `sensor.switchboard_link_health`'s state is a max over *reachable* phones, so
  when the slowest phone drops off entirely it leaves the sample and the number
  **improves** — the sensor's all-time minimum can be its worst moment. The
  state is deliberately unchanged so its recorder history keeps one meaning;
  a new `worst_rtt_is_partial` attribute is `true` whenever any phone is
  missing, so an automation can refuse to threshold on a partial sample.

**The link-health ledger is written atomically.**

- `linkhealth.jsonl` was truncated in place and rewritten (~1.6 MB) on every
  poll — the one durable ledger in `/data/state` that skipped the temp-file +
  `os.replace` idiom `switchboard-callqos` already used. A crash, a full disk,
  or a container stop inside that window left a half-written file. Its test now
  proves the property rather than the happy path: it forces a failure at the
  commit point and asserts the existing ledger survives intact.

**Documentation caught up with the hardware.**

- The "~250 ms cordless idle under Wi-Fi power save" premise — the stated
  justification for splitting wired link health out of the rollup — is stale by
  roughly 30×: the handset now lives on its charger and idles near 9 ms. The
  gap narrowed; the masking did not, so the split stands and the reasoning now
  says why honestly.

All four code changes are mutation-verified.

## 0.51.0

Clears the remaining backlog from the log review and the documentation-parity
audit — the items that were real but not urgent enough to hold up v0.49/v0.50.

**Monitors can no longer look healthy while blind.**

- A pushed Home Assistant sensor never expires, so if the link-health poller
  died while Home Assistant stayed up, its rollup froze at the last good
  reading and everything downstream kept reporting it as current. The rollup
  now carries `measured_at` and `poll_interval_s`, and the device-health
  monitor **refuses to derive gateway health from a stale rollup** rather than
  republishing a frozen snapshot as live. (This is the same mechanism that
  turned a transient warm-up snapshot into a 4-minute false "gateway degraded"
  twice on 2026-08-11.)
- `gateway_ports` is now validated against the configured rooms at start-up.
  It never was, so the 1xx room numbering the docs themselves suggest left
  gateway health permanently "ok" and wired link health permanently "unknown"
  — two monitors reporting healthy precisely because they were watching
  nothing. A mismatch now logs exactly what is wrong.
- `device_health_alerts` was the last option still read with
  `bashio::config.true`, which treats an empty read as false. Bashio can return
  blank transiently at boot, and this value is exported once — so a single
  blank read would silence every cordless and gateway alert for the life of the
  container. It now tests `= "false"` like every other gate.

**The durable log gets denser.**

- Nine lines of per-boot noise are gone. The shipped static `modules.conf`
  noloaded six modules that decline to load anyway, but the generator
  **overwrites** that file, so the silencing was silently lost — the dead
  static copy is deleted and the generator owns the list, plus the two HEP
  capture agents for a protocol this box does not run. `res_http_media_cache`
  is deliberately left alone: its decline reports a genuine missing
  dependency, and a forensic log should keep a signal it might need.

**Alerts identify the right call.**

- A poor-call notification's id was keyed on the Asterisk channel name, which
  restarts its counter at boot — so a later bad call could silently replace an
  earlier unread alert about a different call. The id now carries the leg's
  timestamp; a repeat report of the same leg still collapses to one entry.
- `next_reg` is published as `next_reg_s` and only when it is a real countdown.
  AMI reports "0" whenever no refresh is scheduled, which read like "overdue".

**Documentation now matches the build.**

- Both consoles were described as unauthenticated; the web terminal takes a
  sign-in whenever `console_users` is set (§10, §15, and a §2 row that
  contradicted the row below it).
- `/phonebook.xml` — the cordless handset's remote directory, one of two
  unauthenticated LAN GETs on the ingress port (the other serves announcement
  clips to media players under `/announce/`) — is documented for the first
  time, with the handset settings that point at it.
- `log_level` documents its three real outcomes: four of the seven values are
  identical to each other.
- The options overlay changes **values**, not the six service enable gates
  (those read `bashio::config`, deliberately, for blank-read safety).
- Corrected: 411 does connect on a weaker-but-above-threshold match; dial-a-
  status is capped, not unbounded; dialing 0 clears that room's message-waiting
  indicator; recovery notifications *replace* rather than "clear"; `41` waits
  out the interdigit timer because it is a prefix of `411`; dialing 44 and
  paging from the dashboard are two different implementations; only a
  *confident* room match beats a feature word; `sensor.switchboard_last_call`
  skips calls whose MES is not credible; the fingerprint command needs
  `WP826_HOST=`; and the status/automation labels no longer promise doors or
  "other entities".

Every code change is mutation-verified.

## 0.50.0

A documentation-vs-reality audit compared every promise in the README, the
reference, the security model and the Configuration-tab labels against what the
code actually does. Where they disagreed, this release fixes whichever side was
wrong — the code in three places, the documentation in five.

**Dial-a-status "power" worked on exactly one installation: this author's.**

- The power branch of the status menu was hardwired to four EcoFlow entity IDs
  from one particular home, behind a source comment claiming they were
  "overridable via features.json". Nothing implemented that override, so on any
  other install the branch silently queried entities that do not exist and read
  back an empty report. There are now four real options —
  `status_power_grid` / `_battery` / `_runway` / `_solar` — staged to the voice
  flows like every other entity setting, with **no built-in defaults**, and an
  explicit spoken "power reporting isn't set up" when none are configured.

**A supported trunk setup produced a permanent false alarm.**

- `trunk.registns: false` (a trunk that authenticates per-INVITE and never
  REGISTERs) is a documented option, and the generator correctly emits no
  registration section for it. The v0.48.0 watchdog gated only on
  `trunk.enabled`, read "no registration object" as failure, published
  `unknown` forever and fired a persistent, never-clearing "outside line down"
  on a perfectly healthy trunk. It now checks `registns` too.

**"Say list at any step" now works at every step.**

- The lights menu's final prompt (turn on / turn off / cancel) had no `list`
  handler: saying it matched nothing, burned a retry, and after two tries hung
  up on a caller who had only asked to hear their options. It now re-speaks the
  choices for free, matching the two earlier steps exactly.

**Documentation corrected where the code was right.**

- The three health monitors are **not** independent, and the reference now says
  so plainly: gateway health is derived from the link-health rollup, the
  cordless IP auto-follow reads a link-health sensor, and the trunk watchdog
  runs inside that poller — so `link_health_enabled: false` silently disables
  all of it.
- `mwi_enabled` only controls the dial-0 auto-clear; it never switched the
  message-waiting indicator off. The Configuration-tab label also promised a
  "voicemail or missed-call" indicator — this system has neither.
- `inbound_ext` fails open: an entry that is not a configured room is dropped
  (logged at start), and if no valid entry is left the call rings the whole
  house rather than nothing.
- SECURITY.md no longer claims every accepted LAN-local risk logs a start-up
  warning (two of four do), and now names `.github/codeql-baseline.json`, the
  exemption file the CI gate consults before failing a build.
- The dashboard's Lights panel is documented in both the README and the
  reference for the first time.

Every code change is mutation-verified, including the tempting wrong fixes.

## 0.49.0

Fixes six defects that the v0.48.0 durable log and three days of production
telemetry exposed — including four in what v0.48.0 itself added (the RTCP octet
flags, the trunk watchdog's AMI-down guard and its re-register kick, and the
comments on the speech-to-text budget it raised).

**The new log caught a bug in the release that shipped it.**

- v0.48.0 asked Asterisk for `CHANNEL(rtcp,rxoctetcount)` / `txoctetcount` to
  fill the ledger's `rx_octets` / `tx_octets`. PJSIP in Asterisk 20.11.1 does
  not expose those names: both fields stayed null in **100%** of records and
  every call leg wrote four `Unrecognized argument 'rxoctetcount' for 'rtcp'`
  warnings into the brand-new durable log. The flags are dropped — byte volume
  is derivable from the packet counts, which do populate. The old test passed
  the entire time because asserting that a *string was rendered* proves only
  that we asked, never that Asterisk answered; the replacement test asserts we
  never ask for the rejected names again.

**The gateway no longer reads "degraded" after a restart.**

- The link-health poller left its startup warm-up as soon as the reachable
  count stopped growing. On 2026-08-11 that count sat flat at 6 across two
  consecutive 15 s polls while three FXS ports were still re-registering — a
  false plateau. The poller settled early, froze that stale down-list for a
  full 300 s interval, and the device-health monitor (which reads the rollup)
  reported **"GXW gateway degraded" for ~4 minutes, twice in one day**.
  Warm-up now ends on the precise condition — every *wired* gateway port
  reachable — with the existing poll cap still bounding the wait. The cordless
  and the unused softphone are excluded, since neither is expected to register.

**An unreachable AMI is no longer reported as a dead outside line.**

- `get_registrations()` returned an empty dict for BOTH "AMI unreachable" and
  "no registration configured", so the trunk watchdog's documented skip guard
  was unreachable code: an AMI-down cycle blanked
  `sensor.switchboard_trunk_health` to `unknown` (seen on 6 of 6 restarts) and,
  once settled, would have counted toward the alert and fired a false "outside
  line down". A new `get_registrations_or_none()` distinguishes the two;
  the watchdog now skips the cycle for real.

**Honest margins.**

- The speech-to-text read budget's comments claimed 24 s was ~3× the worst
  observed decode. Production has since measured a **16 s** decode of a 10 s
  recording — the real margin is 1.5×, and a slow decode can no longer be ruled
  out as a cause of a post-connect failure. The budget itself is vindicated:
  that request would have failed outright under the old 8 s limit.

**Emergency calls now fail loudly instead of quietly wrong.**

- This PBX has no E911 service, which the docs have always said — but nothing
  in the dial plan matched `911`. In the default **prefix** mode the outbound
  pattern `_9.` matched it and dialed the remainder, `11`, out to the PSTN: a
  wrong call placed during an emergency. In direct-dial mode it fell through to
  an unexplained congestion tone. Both modes now match `911` explicitly —
  prefix mode also the prefixed form (`<dial_prefix>911`, `9911` by default),
  direct-dial mode also the `933` test number — and answer with a spoken "this
  line cannot reach emergency services — hang up and use a mobile" before any
  trunk pattern can match.

**The trunk auto-re-register was inert and is now real.**

- v0.48.0's recovery kick used `Action: Command` ("pjsip send register"). The
  add-on grants its AMI account `command` for READ but deliberately withholds
  it from WRITE, and Command is authorised against WRITE — so every kick would
  have been rejected "Permission denied", silently, on the only path that
  recovers a dead outside line. It now uses the native `PJSIPRegister` action,
  authorised against `system`, which the account already holds: the recovery
  works with **no widening of AMI privilege**. A new test ties the chosen action
  to the granted classes, so neither half can drift again.

Every behavioural fix is mutation-verified: reintroducing each defect fails its
test (the speech-to-text change corrects comments only).

## 0.48.1

- The config-directory mapping now uses the Supervisor's current `app_config`
  map type. The old `addon_config` spelling still worked but logged
  "App 'Switchboard' uses legacy map type 'addon_config'; use 'app_config'
  instead" on every load — and legacy spellings eventually stop working.
  Same directory, same permissions; the options overlay is unaffected.

## 0.48.0

Closes every defect from the August log audit — headlined by the one that
silently killed inbound calling for 24 hours.

**The outside line can no longer die silently.**

- A 75-minute WAN outage on Aug 9 exhausted Asterisk's default registration
  retry budget (`max_retries=10`), which is a **terminal** state: nothing ever
  retries, and inbound calling stayed dead for 24 hours with zero alerts
  (outbound was unaffected — it authenticates per call). Three fixes:
  - the generated `[trunk-reg]` now sets `max_retries = 10000` plus
    fatal/forbidden retry intervals — the terminal state effectively cannot
    arise;
  - the link-health poller now watches the registration, publishes a new
    **`sensor.switchboard_trunk_health`**, and auto-sends a re-register if it
    ever sees Rejected/Stopped (as shipped, that kick used the AMI `Command`
    action, which the add-on's AMI account is not permitted to send, so it was
    inert until 0.49.0 switched to `PJSIPRegister`);
  - a persistent notification fires after 2 consecutive bad cycles and clears
    itself on recovery.

**Logging actually logs now.**

- The generated `logger.conf` declared its channels under `[general]`, but
  Asterisk only reads them from `[logfiles]` — so the add-on has been running
  with **zero** configured log channels and the durable
  `/data/state/asterisk.log` never existed (console output survived only via a
  block-buffered stdout fallback). Fixed; the file appears on first boot of
  this version.

**Fewer false alarms.**

- The fleet-outage alert's consecutive-cycle gate is sized for the 300 s steady
  cadence, but startup warm-up polls every 15 s — so any restart where the
  gateway took >30 s to re-register could page a false outage. Warm-up cycles
  no longer count.
- Sub-5-second abandoned calls (caller hangs up during the operator greeting)
  no longer classify as "one-way audio" — the transmit side is legitimately
  silent during Answer→Wait(1). Two false pages, since audited, came from this.
- The cordless monitor no longer treats the handset's `moscq: 0.0`
  no-measurement sentinel as a real MOS (scale floor is 1.0), and phone-side
  MOS records now count only when they match a real call in the ledger —
  Home Assistant announce playbacks to the handset were driving false
  "degraded (last call quality poor)" episodes.

**Truer data.**

- `sensor.switchboard_cordless_health` state is now always the health level
  (`ok`/`degraded`/`critical`); it previously flipped between the battery
  number and level strings, which made a battery-driven critical invisible in
  the state. Battery % stays in `battery_pct`. **Breaking** if you graphed the
  state as battery — repoint that graph at the attribute.
- Outbound trunk calls are now attributed to the room that dialed, not the
  outbound caller-ID the dialplan stamps on them.
- Call legs mangled by CDR resets store their RTP-derived duration (a 75 s
  operator session no longer logs as 2 s); the raw value is kept in
  `billsec_raw`.
- The dialplan now passes the extended RTCP telemetry (max/stdev RTT, max rx
  jitter) the ledger has carried null columns for since they were added. (It
  also requested octet counts, which Asterisk rejects; they stayed null and the
  request was dropped in 0.49.0.)

**Speech that waits its turn.**

- The operator's speech-to-text read budget rises 8 s → 24 s: 16 % of voice
  requests (33 % on the worst day) were timing out mid-decode and forcing
  re-record loops.
- whisper-server now runs at `nice 10` so inference bursts can't inflate RTP
  jitter on concurrent calls.

**Test integrity.**

- 17 of 18 test files used a print-only `check()` helper, so under pytest —
  what CI runs — their checks could never fail the suite. Every `check()` now
  asserts. (Arming them surfaced zero hidden failures.) Tests 276 → 293.

## 0.47.0

Reports the wired phones' latency separately from the Wi-Fi cordless.

- New **`sensor.switchboard_wired_link_health`** — the median round-trip latency
  of the gateway's FXS ports alone (`gateway_ports`), with `max_rtt_ms` and
  `ports_measured` attributes. The same figures also appear as attributes on
  `sensor.switchboard_link_health`.
- Why: the existing rollup is a fleet **worst case**, and the cordless idles
  around 250 ms under Wi-Fi power save while its *calls* run 7–18 ms. That is
  honest as a worst case but useless as a trend, and it masked the wired fleet —
  eight ports degrading from 2 ms to 40 ms would not have moved a number pinned
  at 256 by one handset.
- Median rather than mean, so a single handset waking from power save cannot
  drag the figure.
- `sensor.switchboard_link_health` keeps its existing state and meaning, so
  history and any automations built on it are unaffected.

## 0.46.2

Three defects found by analysing the live logs. No feature changes.

- **Cordless poll cycle could abort entirely.** The handset sometimes answers
  with `rtpStatus` as a plain string; `or {}` catches `None`/`""` but not a
  non-empty string, so it reached `.values()` and raised `'str' object has no
  attribute 'values'`. That killed the whole cycle, leaving battery, Wi-Fi and
  MOS unpublished until the next one. Guarded at the call site and inside
  `last_call_mos` (which also now skips non-dict records).
- **Every add-on restart raised a false gateway alarm.** After a restart the GXW
  re-registers its ports on its own timer (~4.5 minutes measured), during which
  "all ports down" is expected — but it was reported as *"the GXW gateway likely
  lost power or its uplink"*, naming the wrong component. An all-down reading in
  the first 6 minutes is now `degraded` with an accurate reason; after that it
  is critical as before, and a partial outage is never suppressed.
- **"wrong password?" became a mis-diagnosis in v0.46.0.** An unreadable admin
  API can now equally mean a `cordless_cert_sha256` mismatch, so the reason
  names both causes.

## 0.46.1

Fixes the options overlay being silently ignored for most service settings.

- The s6 run scripts read their VALUES with `bashio::config`, which parses
  `/data/options.json` directly and therefore **bypassed the overlay**: an
  overlay setting e.g. `cordless_battery_warn_pct` merged cleanly, was logged as
  "overriding", and then changed nothing at all. Ten reads across `devhealth`,
  `rtpmon`, and `wakeup-scheduler` now go through `switchboard-opt`, which reads
  the post-overlay snapshot.
- Service enable **gates** deliberately stay on `bashio::config` — their
  empty-read semantics are load-bearing against a boot race.
- A new test scans every run script and fails on any value read that still uses
  `bashio::config`, so this cannot silently return.

## 0.46.0

Certificate pinning for the WP826 cordless.

- New `cordless_cert_sha256` option. The handset serves a self-signed
  certificate that cannot be replaced, so the health monitor could not validate
  it and connected unverified — while sending the **admin password** on every
  poll. With a fingerprint set, the monitor now compares the presented
  certificate **before** writing the login body and refuses to send credentials
  on a mismatch, so a LAN device impersonating the cordless learns nothing.
- `tools/wp826.mjs` gains the same check (`WP826_CERT_SHA256`), verified once
  before login, plus a `fingerprint` command that prints the value to pin.
- Pinning is opt-in: with the option blank, behaviour is unchanged and the
  monitor logs a one-line note at start saying the certificate is unverified.
- Fingerprints may be pasted in any usual shape — colon- or space-separated,
  upper or lower case, with or without a `sha256:` prefix.

## 0.45.0

Per-room wake-up scenes.

- New `wakeup_scenes` option: a list of `{ext, scene}` rows binding a Home
  Assistant scene to a room extension. When a wake-up call rings that room, its
  own scene fires — so a bedroom wake-up raises the bedroom, and a kitchen
  wake-up raises the kitchen, instead of one whole-house scene firing for every
  room.
- `wakeup_scene` remains the fallback for rooms without an entry, so existing
  installs keep their current behavior unchanged.
- Rows are validated against the configured rooms: an unknown extension is
  logged and dropped, and a non-`scene.` entity is dropped, rather than staged
  into a wake-up that would silently fail at 6 a.m.
- The delivering AGI derives its room from the channel it is running on
  (`PJSIP/<ext>-…`) and falls back to the whole-house scene when the channel is
  not a room endpoint.

## 0.44.0

Console web terminal sign-in, and an administrator options overlay.

- **Web terminal login** (`console_users`): a list of `{username, password}`
  accounts (masked in the Configuration UI). When any account is configured the
  web terminal shows a sign-in page and — the part that matters — the WebSocket
  carrying the actual console session requires the signed-in cookie too.
  Sessions are HttpOnly/SameSite=Strict with a 12-hour lifetime; failed
  attempts are throttled per source address, charged before verification;
  credential comparison is constant-shape. An empty list preserves the
  historical open behavior, and the boot log states which mode is live. The
  telnet console is unchanged — bind it to loopback where the LAN isn't fully
  trusted.
- **Options overlay** (`/config/options-overlay.json`, i.e.
  `/addon_configs/<slug>/options-overlay.json` from the host): a JSON object
  deep-merged over the saved options at every start, for administration when
  the Supervisor options API is unavailable and for scripted config. Dicts
  merge recursively, scalars/lists replace, every overridden key path is logged
  at boot, and a malformed overlay is ignored loudly. The console services read
  their values through the merged snapshot (new `switchboard-opt` helper); the
  service enable flags deliberately stay on the Supervisor options only.
- Test-harness hardening: the config test-suite's `check()` helper now asserts,
  so a failing check fails the run under pytest as well as under the script
  runner, and its script runner auto-discovers tests instead of relying on a
  hand-maintained list that silently skipped new ones.

Hardening applied after an adversarial review of the above, before release:

- The overlay is **type-checked** against the saved options. Previously a
  syntactically valid but wrong-typed value (`{"trunk": "host"}`, a float port)
  raised inside a renderer, failed the init step, and stopped every service —
  Asterisk included. Mismatches are now rejected with a warning, and any other
  overlay failure degrades to "ignore the overlay".
- `GET /static/index.html` served the terminal page with no session, bypassing
  the gate on `/`. The page is now reachable only through the gated route.
- A live console session is re-validated continuously, so `/logout` and session
  expiry now close an **already-open** terminal instead of only blocking new
  ones.
- `POST /login` is same-origin gated: without it, any page a household browser
  visited could burn this address's login attempts and lock the console out.
- The login throttle and session store are lock-protected (every request runs on
  its own thread), and the boot log now derives "gate ACTIVE" from the same
  parser the server uses — a `console_users` list of only invalid rows no longer
  reports a gate that isn't running. The server also logs its true mode.
- `switchboard-opt` falls back to `options.json` when the snapshot lacks a key,
  and the snapshot write can no longer fail the start; the dashboard, console,
  and monitors read the effective view with the same fallback, so a missing
  snapshot degrades to the saved config rather than to nothing.
- New route-level tests drive the real server over a socket (the helper-only
  suite is what let the `/static/index.html` hole through); every fix above is
  mutation-verified.

## 0.43.2

Completes the 0.43.1 sample-config cleanup. No feature changes.

- The generated `modules.conf` also noloads the stock voicemail family
  (`app_voicemail` and its IMAP/ODBC variants, `app_minivm`): voicemail is not
  part of this system — message-waiting is delivered via PJSIPNotify and no
  dialplan line calls `VoiceMail()`. Loaded, these modules only parsed the
  package's sample `voicemail.conf` and logged `Couldn't find mailbox 1234`
  plus a duplicate-application warning at every boot.

## 0.43.1

Attack-surface hardening and a documentation correction, from a full post-migration
settings-and-logs audit. No feature changes.

- The generated `modules.conf` now noloads the legacy protocol stacks that the
  distro sample configs would otherwise autoload: `chan_iax2` (udp/4569),
  `chan_unistim` (udp/5000), `pbx_dundi` (udp/4520), `pbx_ael`, and `pbx_lua`.
  On a host-networked add-on each of those was an open, unused listener directly
  on the LAN; the AEL/Lua demo dialplans (and their sample mailbox hints) also
  spammed the boot log. This is a PJSIP-only system — the entire dialplan is
  generated into `extensions.conf`.
- Corrected the documented Asterisk major version: the add-on ships **Asterisk
  20** (from the Home Assistant Alpine 3.21 base image), not 21, as the boot log
  has always reported. README, DOCS, and the image comments now match the
  runtime.

## 0.43.0

Busy-guard on the handset announce endpoint: an announcement is no longer
originated to a phone that is already on a call.

- `POST /api/announce/{ext}` now reads the target's device state
  (`DEVICE_STATE(PJSIP/<ext>)` via a channel-less AMI `Getvar`) immediately
  before the originate. When the phone is on or being offered a call
  (`INUSE` / `RINGING` / `RINGINUSE` / `BUSY` / `ONHOLD`), the call is not
  placed: an INVITE to a busy phone cannot auto-answer (the intercom
  `Call-Info` header acts only on an idle device) and instead rings the
  handset as call waiting — a phantom ring right after an alarm announcement
  when a duplicate dispatch reaches a handset still in its announce call.
- A skipped announcement is logged and reported as
  `{"ok": true, "skipped": "busy", "device_state": …}` (HTTP 200), so callers
  treat it as handled rather than re-queueing identical content behind the
  call in progress.
- The guard fails open — an unreadable device state (AMI hiccup) never blocks
  an announcement — and applies only to the announce endpoint: ordinary
  inbound/outbound calling, paging, test rings and wake-up calls are
  unchanged.
- New `ami.get_device_state` / `ami.device_busy` helpers, covered by
  wire-level and truth-table tests in `tests/test_webui.py`.

## 0.42.3

Repository cleanup: unused code removed and documentation reconciled with the
source. No add-on behaviour changes.

- Removed three unused helpers with no callers — `ami.get_contacts`,
  `ami.get_channels`, and `mwi_store.all_flags` — each superseded by
  `ami.get_status_bundle` / `mwi_store.exts`. Their underlying `*_from_blocks`
  parsers remain in use and are unaffected.
- Dropped an obsolete `DOCS.md` §14 troubleshooting row describing a web-terminal
  `ValueError` at start as harmless; that startup race was eliminated in 0.29.1, so
  such a `ValueError` now indicates a genuine fault rather than a benign one.
- Removed the inert `armv7` base image from `build.yaml`; the manifest, README, and
  DOCS all declare `amd64`/`aarch64` only.
- Corrected a stale `switchboard-config` comment that described the tmpfs AMI secret
  file as `0600`; it is created `0640`, as `SECURITY.md` already documents.
- Genericized the SIP-trunk POP hostname in the test fixtures to the provider POP
  the documentation uses as its example, completing the 0.42.2 hygiene pass.

## 0.42.2

Public-repo hygiene: no real home network details or personal contact in the tree.

- Genericized every real LAN address to the example range `192.168.1.x` across the
  documentation, the shipped monitors (their fallback defaults), the tools, and the
  test fixtures. No add-on behaviour changes — the affected values are fallback
  defaults and examples that a live install overrides.
- Corrected the documented `cordless_ip` default to `""` (matches the shipped
  manifest; a live install auto-follows the cordless via `cordless_ext`).
- Vulnerability reports now route through a GitHub Security Advisory rather than a
  personal email; the maintainer field no longer carries a personal address.
- Removed `STATUS.md` — an internal, stale maintainer handoff that documented the
  reference deployment; `README.md` and `switchboard/DOCS.md` are the reference.
- The `wp826-cli.exp` tool reads `WP826_HOST` (matching `wp826.mjs`) instead of a
  hard-coded address.


## 0.42.1

Fix: one-way-audio detection missed a near-dead direction (not just a fully dead one).

A live call scored "excellent" despite receiving **one** inbound RTP packet across
38 seconds — the caller's audio never reached the PBX. The one-way detector treated
a direction as dead only when its packet count was *exactly* zero, so a lone stray
packet (`rxcount=1`) read as healthy. It now treats a direction carrying fewer than
~10 packets over the whole call as dead — a live G.711 leg streams ~50 packets/s
even in silence (VAD is off), so a handful of packets is effectively no audio. The
existing guard (require >50 packets on the *live* side) still prevents a call-setup
blip from false-alarming. Found by the durable `callqos.jsonl` ledger during a log
audit; the monitor otherwise correctly flagged 9 genuinely rough calls out of 66.


## 0.42.0

Documentation: a generated Word + PDF manual, built and attached automatically.

`scripts/build-docs-docx.py` assembles README + SECURITY + DOCS.md into one
printable manual — an editable **.docx** (via pandoc) and a reader-friendly
**.pdf** (via LibreOffice, no LaTeX) — and a new `docs` CI workflow builds both
on every push to main and every pull request into main (uploaded as an artifact,
so a DOCS.md that stops converting fails the check) and attaches them to each
published GitHub Release. Same process the ecoflow-panel and zwave repos use.

The reference itself was refreshed for the current release: the real
prefix-free **direct-dial GXW dial plan** and the **SSH CLI** config path (with
the `P85 = 3 s` rotary-safe send delay), the **full-screen operator console** with
its trunk-registration / STT-health / per-room-RTT signals, and a new
**"Reproducing on new hardware"** chapter (rebuild from a release tag; restore
config from a Home Assistant backup).


## 0.41.1

Fix: saying just "time" to the operator now reaches the talking clock.

Whisper transcribed a caller's "time" request correctly (heard `Time.`), but the
operator's clock trigger only listed multi-word forms ("the time", "what time
is it", "time please"…) and not the bare word **"time"**, so the most natural
utterance matched nothing and the operator gave up. Added `time` (plus "the
current time" / "got the time") to the clock phrases. Whole-word matching still
protects fragments — "anytime", "overtime", "bedtime" don't trip it — and a
confident room match still wins first, so nothing named after the word is
shadowed. No other feature had a bare-word gap (weather/power/directory/announce/
page/intercom all already resolve as single words).


## 0.41.0

Full-screen operator console + the new signals mirrored into the TUI.

The telnet/browser console now uses the **whole terminal width** instead of a
72-column board floating in the middle: the rules span the full width, the header
puts the title on the left and the online/on-call/clock stats on the right edge,
and each room row right-aligns its live **link RTT** (idle qualify round-trip) and
any notable contact status. A compact status line under the header shows the same
two signals the web dashboard got in 0.40.0 — **trunk SIP registration** (green
Registered / red Unregistered / grey Unknown) and **resident-STT health** (green
resident / amber CLI fallback). It's still vertically centered and degrades
cleanly on a narrow window (the right-aligned detail drops rather than wrapping).

The trunk-registration and STT-health reads are on their own 20s throttle (they
each cost an extra AMI login / loopback probe), separate from the ~3s board poll,
so console AMI churn stays negligible. No behavior change to calls or routing.


## 0.40.0

Dashboard: trunk registration status + resident-STT health.

The header sub-line now shows two things it never surfaced before:
- **Trunk registration** — for an enabled outside line, its live SIP registration
  state (green *Registered*, red *Rejected/Unregistered*, grey *Unknown*), read via
  the AMI `PJSIPShowRegistrationsOutbound` action. A dead trunk registration
  (wrong secret, NAT pinhole, provider down) kills all PSTN calls but was
  previously invisible in the UI.
- **Resident STT** — an amber *"STT: CLI fallback"* when the whisper-server isn't
  answering (so voice recognition is silently running on the slow per-call
  whisper-cli); quiet when it's resident or intentionally disabled.

Both ride their own longer-TTL caches (20s / 8s) so the hot `/api/status` path and
its 3-tuple bundle are untouched; the whisper probe is a 1s loopback GET. Completes
the dashboard observability alongside the per-phone link health added in 0.39.0.
(The telnet/browser TUI mirror of these is coming next.)


## 0.39.0

Dashboard now shows per-phone link health (contact status + round-trip time).

Each registered, idle room card now displays its SIP contact status and idle
round-trip time (e.g. "Reachable · 2.4 ms") beneath the status pill — the data was
already collected (AMI ContactList RoundtripUsec, surfaced in /api/status) but never
rendered. At a glance you can now see which handsets are responding quickly and spot
a laggy one (e.g. the Wi-Fi cordless) without opening logs. Rendering-only change to
the web dashboard; no new polling. (Trunk-registration status and whisper-server
health indicators are coming next.)


## 0.38.0

Voice operator feels snappier — the ~1s recognition now hides behind the prompt.

Every voice flow (dial-0 operator, dial-a-status 45, directory 411, announce 46,
wake-up 42, automation 43) recorded your speech, played "one moment," and *then*
ran whisper — so the ~1s of recognition was dead air added after the prompt. Now
the transcription is started (as a background process) just BEFORE the "one moment"
prompt and collected just after, so the ~0.9s of prompt audio plays OVER the
inference instead of before it. That shaves roughly the prompt's length off every
voice interaction, cutting the post-speech wait from ~2s to ~1s.

Safe by construction: the STT child reads its input from the recorded WAV file
(stdin=/dev/null) and only talks to the loopback whisper-server — it never touches
the AGI's stdin/stdout, so it runs concurrently with the (blocking) prompt playback
without any chance of corrupting the Asterisk AGI protocol stream. The 25s STT
backstop, error handling, and the recognition result contract are unchanged.


## 0.37.0

Operator greeting now advertises the voice features, plus public-repo hygiene.

- **Greeting** — dial-0 now says "Say a room name, or ask for the time, weather,
  directory, or lights," so the voice features (added in 0.33.0) are discoverable
  instead of hidden. (Inbound outside calls still ring every room by default:
  `inbound_ext` stays blank; set it to the cordless's extension to ring only it.)
- **Public-readiness** (the add-on is open-source): genericized the example
  provider username and caller-ID in the test fixtures to fictional values
  (`100000_switchboard`, a 555-0100 reserved number) so no real account identifier
  or home phone number ships in the repo; neutralized the shipped default
  `cordless_ip` (was a real-home address) to empty (device-health auto-follows the
  cordless's registration anyway); hardened `.gitignore` against accidentally
  committing secrets/state. No secret was ever committed — nothing required
  rotation (verified against full git history).


## 0.36.0

Hardened the whisper-server RAM gate against the boot-race that already bit the
console services (v0.30.1).

The resident speech recognizer idles (`exec sleep infinity`) only when no voice
feature is enabled. That gate was the last one still written as a multi-flag
`! bashio::config.true` chain — and bashio can momentarily read a **blank** options
value at boot / during a reload, which `! bashio::config.true` treats as "not
enabled". A transient all-blank read would therefore satisfy every clause and
**permanently idle the recognizer even with features on** (s6 sees the idle process
as "started" and never restarts it), silently forcing the slow per-call
`whisper-cli`. The gate now idles only when every feature reads an explicit literal
`false`; a blank read falls through to "stay resident" (the safe default). The gate
lint (`test_run_gates.py`) is now multi-line-aware so this class can't creep back.


## 0.35.0

Direct dial now **requires a leading `1`** (NANP 11-digit) instead of also
accepting a bare 10-digit number.

0.34.0's direct mode routed both 10- and 11-digit numbers. The bare-10-digit
pattern was the problem: it made feature codes **41–46** and any extension
starting **2–9** (i.e. **20**) look like the *start* of a phone number, so on
analog phones the gateway had to wait out its inter-digit timer before dialing
them. Requiring the `1` (dial **`1` + the 10-digit number**) removes that: with no
bare-10 pattern, feature codes and extension 20 dial instantly. Only extensions
**12–19** still pause briefly — unavoidable, since they start with `1` exactly
like an 11-digit number.

A bare 10-digit number is no longer routed (falls to Congestion — add the `1`).
`011` international and `1-900` premium stay blocked; the anti-toll-fraud guards
and the 911-not-routed behavior are unchanged. Prefix mode (the default) is
untouched.


## 0.34.0

Outside line: **dial numbers directly, without the `9` prefix** (opt-in).

A new trunk toggle **`direct_dial`** (default off) lets you dial a phone number
straight, like a cell phone — no outside-line prefix. When it's on, a **10-digit**
(`202-555-0123`) or **11-digit** (`1-202-555-0123`) US/Canada number routes out the
trunk, while your 2–3-digit extensions and feature codes still ring internally. The
system tells them apart by number **length** (NANP patterns), since without a prefix
that's the only signal. `011` international and `900`/`1-900` premium stay blocked,
and the anti-toll-fraud guards (transferred-in callers can't reach the trunk) are
unchanged. **911 is intentionally not routed** — this trunk has no E911, so use a
cell phone for emergencies.

Why a toggle and not just blanking `dial_prefix`: the Home Assistant options form
reverts a cleared optional field to its default (`9`), so blanking the prefix didn't
actually disable it — it silently reverted. `direct_dial` is the dependable switch;
it overrides `dial_prefix` when on. Prefix mode (the default) is byte-for-byte
unchanged.


## 0.33.1

Cosmetic: the Switchboard title icon is now a **classic telephone** (☎️) instead
of an electrical plug (🔌), across both the web dashboard header and the operator
console (telnet/browser) headers — matching the `mdi:phone-classic` sidebar icon
and the antique-phone theme. The console uses the emoji-presentation form (with
its variation selector) so it still measures two terminal cells and the board
stays aligned.


## 0.33.0

The operator now recognizes and hands off to **any** feature, not just rooms.

Before, dialing **0** and speaking only routed to a room (or the lights/wake-up
intents). Now the voice operator also understands requests for the **talking clock**
("what time is it"), **house status** ("weather", "power", "battery", "solar",
"thermostat"…), **directory assistance** ("directory", "who's here", "room list"),
**announce** ("make an announcement", "over the speakers"), and **page/intercom**
("page everyone", "all call"). It classifies the spoken request and hands the caller
to that feature's own menu — same as if they had dialed the feature's code directly —
so there's nothing new to memorize. Room names still win over feature words, and a
feature the caller names but that's disabled falls through to a graceful goodbye.

Recognition is offline (whisper.cpp, no cloud). Room-vs-feature is resolved by
match *confidence*, not a fixed order: a confident room match (an exact name or
synonym) always wins, so a handset named "Weather" or "Battery" still connects by
name; only then do the feature words get a look, so a bare word like "page" isn't
misrouted to an unrelated room it merely shares letters with ("Garage"); and a
lower-confidence but genuine room match ("kitchin" → Kitchen) still connects after
that. Wake-up and lights already worked; this generalizes the same hand-off to
clock, status, directory, announce, and page.


## 0.32.0

Device-health monitor auto-follows the cordless's IP (no DHCP reservation needed).

The WP826 cordless is on Wi-Fi and can take a new DHCP lease after a reboot, which
used to break battery/Wi-Fi/MOS monitoring until `cordless_ip` was hand-edited (and
falsely flag the alarm endpoint "unreachable"). Now: the link-health monitor
publishes each phone's registered contact IP (`contact_ip` on
`sensor.switchboard_link_<ext>`), and the device-health monitor takes the cordless's
**current** IP from its live SIP registration via the new **`cordless_ext`** option
(default `19`) — so it auto-follows wherever DHCP puts the phone. `cordless_ip`
remains as the fallback (used when the cordless is unregistered / rtpmon is off /
`cordless_ext` is blank). No reservation required; a lease change no longer blinds
monitoring. IP changes are logged to the add-on log.


## 0.31.0

Forensics: much longer log retention + a durable log that survives reboots.

- **Dropped the SIP security-event flood.** `ChallengeSent` + `SuccessfulAuth` on
  every ~60 s re-registration across the fleet were **~97% of all log volume**,
  capping the add-on log's retention at ~11 h and crowding out the operational
  events that matter in a post-mortem. `res_security_log` is now noloaded, so the
  live log holds **weeks** instead of hours. Registration state is unaffected and
  still tracked durably by the link-health monitor (`linkhealth.jsonl`) — a phone
  that fails to authenticate still shows as unregistered there — so nothing useful
  is lost, only the redundant per-attempt spam.
- **Added a durable Asterisk log on the persistent `/data` volume**
  (`/data/state/asterisk.log`). Unlike the container journal (RAM-backed, rotates
  in hours) and the host journal (wiped by a reboot), this survives add-on restarts
  **and host reboots** — so the next time something like the RTP `Network
  unreachable` collapse happens, the evidence is still there afterward. Scoped to
  `notice,warning,error` (no verbose/debug, no security flood), so it grows
  glacially: negligible SD wear, no rotation needed. (This did not take effect:
  the channels were written under `[general]`, which Asterisk ignores, so the
  file first appeared in 0.48.0.)

No functional/telephony change. Note: the *host* systemd journal is still
RAM-backed and erased by a reboot — capturing host/kernel/Supervisor logs across a
reboot needs off-box syslog forwarding, which is a Home Assistant host-side setup.


## 0.30.2

Honesty cleanup — no behavior change. (1) Removed the `announce_tts_engine` option:
it was write-only dead config (staged into `features.json` but read by nothing — the
dial-46 announcement voice is, and has always been, on-box espeak-ng), so a setting
that claimed to pick the announcement TTS engine actually did nothing. Dropped from
`config.yaml`, `translations/en.yaml`, and the config generator (49 options now). (2)
Fixed three stale "no ffmpeg / WAV only" comments in `announce_asterisk.py` and
`app.py`: ffmpeg *is* best-effort installed and the `/api/announce` `{url}` branch
uses it to decode a non-WAV clip (e.g. an MP3 from HA's tts_proxy) — the docstrings
predated that and contradicted the code. Tests updated to pin the removal.


## 0.30.1

Service enable-gates survive a boot-time config-read race. Each optional longrun
(console-web, operator-console, rtpmon, devhealth, wakeup-scheduler, whisper-server)
idles with `exec sleep infinity` when its feature is off. The gate keyed off
`bashio::config.true 'flag'`, which returns false both for a genuine `false` **and**
for an EMPTY read — and `bashio` can momentarily read blank options at boot (seen
live: the console-web run script logged `console_enabled: false` while the stored
value was `true`). Because an idle process looks "successfully started" to s6, s6
never restarts it, so an *enabled* service could be **permanently idled** until the
next lucky restart — which is exactly what took the console-web browser terminal
offline after the 0.30.0 deploy (the phone system, dashboard, and telnet console
were unaffected). The gates now idle only on an explicit `false`, so a transient
empty read runs (these features all default enabled). New `test_run_gates.py` pins
the anti-pattern out. This is the enable-gate analogue of the v0.29.1 port-parse
hardening.


## 0.30.0

Documentation rewritten from scratch, verified against source. `README.md`,
`switchboard/DOCS.md`, and `STATUS.md` were fully rewritten to match the current
system, and a new `switchboard/SECURITY.md` documents the security model, the
toll-fraud threat model, and the accepted LAN-local risks (the unauthenticated
consoles). The old docs had drifted: they advertised "G.722 and Opus offered" and a
configurable codec list (the add-on has been **G.711 µ-law only** for many releases),
listed only feature codes 0/41–44 (the real set is 0, 41–46, and 411), and STATUS.md
still described v0.1.2 with "no phones registered." Every option, sensor, extension,
port, and default in the new docs is drawn from the source. `tools/wp826-pcodes.md`
was reconciled to its final state (the earlier file appended "DONE" sections without
clearing the contradicting "TBD/OPEN" text) and its stale `wpcli.exp` filename
reference fixed to `wp826-cli.exp`. Hygiene: the Dockerfile `io.hass.version` label,
which had been left at a stale `0.5.0`, now matches the manifest version;
`.pytest_cache/` is gitignored. No functional code change — the add-on image behaves
identically.


## 0.29.1

Console web terminal: survive an empty port env. During the v0.29.0 config-schema
migration, `bashio::config 'console_web_port'` briefly returned an empty string while
Home Assistant rewrote `options.json`, and `server.py` did
`int(os.environ.get("CONSOLE_WEB_PORT", "8100"))` — whose default only covers an
*absent* key, not a set-but-empty one — so it raised `ValueError: invalid literal for
int() with base 10: ''` and the longrun crash-looped until s6 restarted it (the service
self-recovered once the config settled, but the traceback was alarming and recurs on
every schema-changing deploy). Both port parses now use a shared `_env_int()` helper
(`int(get(name, "").strip() or default)`, the same idiom already used by console.py,
rtpmon, and devhealth), and the s6 run script defaults the port in bash too so the log
line is never blank. New regression test loads `server.py` with an empty port env and
asserts it imports without raising. No config or alarm-path change.


## 0.29.0

Friendlier Configuration tab. Added `translations/en.yaml` so every option shows a
proper label + inline help instead of its raw key (`device_health_enabled` →
"Device-Health Monitor" with a sentence explaining it), across all 50 options — core,
voice operator, the call-quality + device-health monitors, announcements, the consoles,
clock/wake-up, feature codes, rooms, and the SIP trunk. Input-type polish: the announce
API token is now a masked `password` field, and the single-extension feature-code fields
(clock/wakeup/automation/page/status/directory/announce _ext) validate as 2–6 digit
numbers in the form. `trunk.inbound_ext` stays a free string — it legitimately holds a
comma-separated list (e.g. `19,20`). A new test pins the translation file to the option
list so a future option can't ship unlabeled.


## 0.28.0

devhealth refinement (live-tuning). The cordless MOS signal now uses the NEWEST call
(by stopTimeSecond) and only flags it when that call was BOTH poor AND recent (within
15 min), instead of the min across the phone's retained RTP history — an old bad call
was pinning the sensor 'degraded'. callqos still owns per-call alerting; here MOS is a
supporting current-state signal. Unknown-age MOS is not flagged (conservative).


## 0.27.0

Proactive device-health monitor for the fleet's two "smart" devices — the WP826
cordless (the alarm/announce endpoint) and the GXW4216 gateway. rtpmon already
watched SIP registration + RTT and fired a FLEET-outage alert (>= half the fleet
down), but two blind spots remained: (1) the cordless is a battery + Wi-Fi device
where power alarms are announced, and its battery dying / Wi-Fi weakening / per-call
audio degrading are all invisible to Asterisk (the callee RTP leg is unmeasurable
from the PBX); (2) a SINGLE critical device offline (the cordless alone; the whole
gateway) never trips the half-the-fleet gate.

New `devhealth` service polls the WP826's OWN HTTP API (the same one `tools/wp826.mjs`
uses) for battery %, Wi-Fi RSSI, and per-call MOS/jitter/loss, and derives GXW health
from rtpmon's rollup (the reliable, already-gathered registration signal — the GXW
blocks ICMP/HTTP off its subnet, so an independent ping would false-alarm on a healthy
gateway). It publishes `sensor.switchboard_cordless_health` + `sensor.switchboard_gateway_health`
(graphable), and fires a one-shot `persistent_notification` on an unhealthy transition
(consecutive-cycle hysteresis, escalation re-alerts, recovery collapses the entry) —
CRITICAL when the cordless is offline or its battery is discharging under 15%, or all
gateway ports drop; DEGRADED for weak/lost Wi-Fi, a low battery that is discharging but
still above the critical level, poor recent MOS, or some gateway ports down. Off by
default until `cordless_password` is set for the deep (battery/Wi-Fi/MOS) checks;
reachability + gateway health work without it. New options:
`device_health_enabled|interval|alerts`, `cordless_ip|password`, `gateway_ports`,
`cordless_battery_crit_pct|warn_pct`, `cordless_wifi_min_signal`.


## 0.26.0

Distinctive ring for outside-line calls, done properly. The `[sw-alert]` pre-dial
subroutine now tags inbound-trunk INVITEs with a plain-text `Alert-Info: <…>;info=outsideline`
instead of `info=Bellcore-drN` (which only changed the ring *cadence*, not the tone —
the reason it "didn't sound different"). The WP826 cordless has a Match-Incoming-Caller-ID
rule (account P1488="outsideline" → ring tone 3) that plays an obviously different ring
for any call carrying that tag. The WP826 side was set with the new `tools/wp826.mjs`
scriptable config client (no browser) — see `tools/wp826-pcodes.md`.


## 0.25.2

The announce URL branch now transcodes non-WAV audio: Home Assistant's tts_proxy
serves MP3 by default (even for Piper), which the pure-Python WAV reader can't
decode. Added ffmpeg to the image and an ffmpeg fallback in render_url_to_8k
(fetch -> WAV directly, else ffmpeg -> 8 kHz mono WAV), so the HA media_player path
(tts.speak / the ecoflow-panel alerts -> media_player.cordless_speaker) actually
plays on the cordless. Best-effort: without ffmpeg the {url} branch is WAV-only; the
{text} branch is unaffected.

## 0.25.1

Announce now auto-answers onto the cordless speaker (it was ringing instead): the
originate carries the standard SIP intercom header `Call-Info: <sip:...>;answer-after=0`,
which the WP826 honors ("Allow Auto Answer by Call-Info/Alert-Info" is on) — so an
alert plays hands-free. The distinctive-ring Alert-Info now uses the proper
`<uri>;info=Bellcore-dr2` form (the bare token wasn't recognized); note Bellcore only
changes ring CADENCE — a different ring TONE for outside calls is a handset
Match-Caller-ID rule (GUI).

## 0.25.0

Make the cordless a home-wide announcer and give it a distinctive outside-line ring.

**Announce endpoint (`POST /api/announce/{ext}`).** Speaks a message OUT a room
handset: render TTS (`{"text": ...}` via espeak, or `{"url": ...}` fetching a WAV,
e.g. `tts.piper`) to an 8 kHz clip Asterisk `Playback` can read, then originate a
call to that handset (meant to auto-answer; as shipped it rang instead, until
0.25.1 added the `Call-Info` intercom header). This is the SIP equivalent of a
`media_player` — a companion HA custom-component exposes it as
`media_player.cordless_speaker`, so any HA TTS/automation (and the ecoflow-panel's
audible alerts) can announce to the cordless exactly like the ecobee speakers. The
endpoint is Supervisor/loopback-only, or reachable over the LAN with the new
`announce_token` (so the Core-container component can trigger it); it can only play
a local clip to a configured ext, never place an outside call.

**Room directory (`GET /phonebook.xml`).** Serves the configured rooms as Grandstream
GS-Phonebook XML for the WP826's Remote Phonebook, so the cordless shows room NAMES
on caller-ID and dials by name.

**Distinctive ring for outside calls.** Inbound trunk calls tag the INVITE to the
answering handset with a Bellcore `Alert-Info` (via a `b()` pre-dial subroutine),
meant to make the WP826 cordless ring differently for an outside call than a
room-to-room call (it did not: the bare `Bellcore-dr2` token was not recognized —
see 0.25.1 — and a Bellcore tag changes only the ring cadence — see 0.26.0). Analog
handsets ignore the header; the inbound leg stays `r`-only (no re-armed
DTMF-transfer toll-fraud path).

New `announce_asterisk.py` (dependency-free 8 kHz resample; no ffmpeg/audioop).
Adversarial review before ship fixed: the async handler now offloads its blocking
render/originate off the single event loop (no webui freeze); the URL fetch refuses
redirects and blocks loopback/link-local/reserved hosts (SSRF); clip names are uuid
(no same-second collision); the token is read per-request. Suite: 1489 checks, 0 failures.

## 0.24.0

Findings from a 24h health + call-quality review (multi-agent, adversarially
verified against the live callqos/linkhealth ledgers).

**Fleet-outage availability alert (the real gap).** The link-health poller had
*recorded* an ~11h overnight window where all 8 wired GXW FXS ports lost SIP
registration together (the gateway's SIP stack wedged — the same-subnet WiFi
cordless stayed up, and the inbound DID routes to it, so nothing looked wrong) —
but nothing *alerted*. The poller now fires one persistent notification when a
large fraction of the fleet is unreachable at once (a shared gateway dropping, not
one handset asleep), and a recovery notice when it clears. A two-consecutive-cycle
gate rejects the single-sample "all Unregistered" collector blips. Gate with the
new `link_health_alerts` option (default on).

**Fewer false poor-call alerts.** The 24h ledger showed half the "poor" pushes were
telemetry artifacts, not real audio:

- Asterisk reports `MES=0.0` for a direction it couldn't score yet (a short / setup
  leg with no RTCP) — that sentinel was fed straight into the worst-of score and
  flagged "poor" (e.g. a 4s operator greeting). `MES=0` is now treated as no-data.
- A *collapsed* MES (<40 ≈ MOS 2.0) alongside ~0% loss, only-packetization jitter,
  and a low RTT is a re-INVITE/transfer glitch, not real audio (that MOS is
  physically impossible without heavy loss/jitter). Such a reading is dropped from
  the score. Genuine degradation — which always brings real loss and/or jitter — is
  kept, and one-way audio is still caught by packet counts. The raw `mes_rx`/`mes_tx`
  stay in the ledger verbatim.

The review also confirmed the wired path is already at the latency/jitter floor
(G.711 u-law, VAD off, RTP marked DSCP 46/EF, ~2.5ms LAN RTT), so no gateway audio
settings were changed; the only real call degradation is the WiFi cordless, which
is an access-point/RF matter, not a PBX one.

## 0.23.2

Refine the v0.23.1 warm-up so a *straggler* phone isn't frozen `offline` after a
restart. v0.23.1 settled to the steady interval as soon as the FIRST phone
registered — but the GXW's eight FXS ports re-register over a short window, so a port
that registered a beat late (seen live: ext 17 read `offline` while its siblings were
already up) got stuck offline until the next 300 s poll.

The poller now settles only once the registered count **stabilizes** (stops growing
across a poll), or the ~2 min cap elapses — so all re-registering phones are counted
before it drops to the steady cadence. Genuinely-offline phones (a de-registered
cordless, an unregistered softphone) still settle correctly at the plateau.

## 0.23.1

Fix the link-health poller showing every phone `offline` for a full interval after a
restart. The first poll can run while the phones are still re-registering with
Asterisk (they re-REGISTER a few seconds after it boots), so it published an
all-offline snapshot that then sat there until the next 300 s cycle — verified live:
right after the v0.23.0 deploy all 10 phones read `offline` even though they came
back reachable seconds later.

The poller now runs a short **warm-up cadence** (every 15 s, up to ~2 min) at startup
until a phone actually registers, then settles to the steady interval — so the
sensors reflect reality within seconds of a restart instead of minutes. A genuinely
all-down fleet still settles at the cap.

## 0.23.0

Make a de-registered phone **visible** in link-health instead of vanishing. The
v0.22.0 poller keyed off live contacts only, so a phone that dropped its
registration — notably the WiFi cordless, which de-registers when idle — simply
disappeared from the sensors (the one phone you'd most want to watch).

The poller now builds its roster from Asterisk's **configured endpoints**
(`PJSIPShowEndpoints`) and cross-references registrations, so every configured
phone always has a sensor:

- `sensor.switchboard_link_<ext>` reads its **RTT** when reachable, or a
  non-numeric state when not: **`offline`** (configured but de-registered) or
  `unavailable` (registered but its qualify is failing / just dropped). Each sensor
  also carries a `reachable` attribute — trigger an HA automation on
  `reachable: false` to catch a phone the moment it stops answering (a dropped
  cordless flips within ~2 qualify cycles), whichever non-numeric label it lands in.
- `sensor.switchboard_link_health` gains an `offline` / `offline_exts` split
  alongside reachable/unreachable.

Still read-only and off the call path; the SIP trunk stays filtered out.

## 0.22.0

Add an **idle link-health poller** (`switchboard-rtpmon`) so a degrading link — the
WiFi cordless especially — is visible on a Home Assistant trend graph *between*
calls, not only while one is up. (Live testing showed the cordless swing from MOS
1.4 to 4.3 on back-to-back calls; this catches that variation continuously.)

Every `link_health_interval` seconds (default 300) it reads Asterisk's own PJSIP
qualify — the OPTIONS keepalive it already sends each phone — over AMI, and publishes:

- **`sensor.switchboard_link_<ext>`** per phone — qualify RTT in ms (graphable),
  `unavailable` when the phone is offline, with status/name as attributes.
- **`sensor.switchboard_link_health`** — a rollup: worst reachable RTT as state, the
  reachable/unreachable split + which extensions are down as attributes.
- **`/data/state/linkhealth.jsonl`** — a capped history for offline analysis.

Read-only and off the call path: an AMI hiccup just skips that cycle. Gate with
`link_health_enabled` (default on). This replaces the originally-planned
channelstats-based "both-legs" capture, which proved unusable on this system
(`pjsip show channelstats` returns no valid rows for bridged calls) — and was
redundant anyway, since each call's initiating record already carries both
directions.

## 0.21.1

Fix poor-call notifications silently not firing. Live-verified v0.21.0 on a real
degraded call (a cordless call that scored MES 59 — the telemetry caught it): the
`[rtpqos]` log line, the JSONL ledger, and `sensor.switchboard_last_call` all
populated correctly, but the persistent notification never appeared.

Root cause: the sink does two HA calls on hangup — set the sensor, then create the
notification. The dialplan backgrounds it with `&`, but Asterisk destroys the call
channel the instant it hangs up, and that cut the process off *after* the sensor
push but *before* the notification. The sink now **detaches into its own session**
(`--detach` → `fork`+`setsid`) so channel teardown can't kill it mid-push. Verified
the notify path itself is correct (it fires cleanly when run to completion).

## 0.21.0

Turn the per-call `[rtpqos]` log line into **visible, proactive telemetry** in Home
Assistant — you no longer have to grep the add-on log to know how a call went.

Each phone-originated call's `h`-extension now also pushes its numbers to a new
`switchboard-callqos` sink (backgrounded via `TrySystem`, so it can never delay or
wedge a hangup):

- **`sensor.switchboard_last_call`** — the worst-direction Media Experience Score
  (numeric, so HA's Recorder graphs the trend), with codec, duration, per-leg
  loss/jitter/RTT/MES carried as attributes.
- **A persistent notification** (the bell menu) when a call scores poorly — MES
  below ~70 (≈ MOS 3.5), over 3% loss, or 400 ms+ round-trip — naming the reason
  and extension. Keyed by channel so it can't spam; gate it with the new
  **`call_quality_alerts`** option (default on).
- **`/data/state/callqos.jsonl`** — a durable, capped ledger of the last 300 legs
  (readers dedupe by channel), so the raw record is always there for analysis.

Quality is scored on the *worse* direction and *worse* loss, so a partial one-way
problem (e.g. a WiFi-cordless call that read MES 59 in only the receive direction)
can't hide behind a healthy reverse path — and a *total* one-way call (one direction
carrying real traffic while the other is dead) is detected explicitly and flagged
poor, since a dead direction reports no MES for the worst-of scoring to catch. The
context also passes its originating tag (`rooms`/`operator`/`directory`/`from-trunk`)
through the `h`-extension Gosub, so every record and log line attributes the leg.

The `call_quality_alerts` opt-out is honored through the asterisk-readable
`features.json` (the dialplan runs the sink as the asterisk user, which can't read
root-only `options.json`), and non-finite RTCP values (`-nan`/`-inf`) are neutralized
before argument parsing so a degraded leg is still recorded rather than dropped.

## 0.20.0

Make the per-call RTP quality logging from 0.19.0 actually work.

0.19.0 wired the telemetry but it silently logged nothing — diagnosed live over the
Asterisk CLI:

- It used `CHANNEL(rtpqos,audio,…)` (the old chan_sip accessor), which returns
  "unavailable" on chan_pjsip. The correct accessor is **`CHANNEL(rtcp,…)`**.
- It read the stats in a hangup *handler*, which runs *after* Asterisk has already
  torn down the RTP instance. The read now happens in the context's **`h` (hangup)
  extension**, while the RTP is still alive.

So every phone-originated call now really does log a `[rtpqos]` line — grep the
add-on log for it — with jitter, packet loss, round-trip, codec, duration, hangup
cause, and the **Media Experience Score** (rxmes/txmes, ~88 ≈ MOS 4.3). Verified on
live room-to-room calls (0 loss, ~2 ms RTT, MES ~88). Trunk legs are skipped because
the trunk provider sends no RTCP — nothing to measure there.

This also simplified the dialplan: the 0.19.0 per-Dial `b()` handler and caller-side
pushes are gone (they were the broken path), so the Dials are back to their plain,
already-reviewed flags — the toll-fraud `r`-only inbound / `rT` outbound posture is
byte-for-byte what it was before 0.19.0.

## 0.19.0

Per-call RTP quality telemetry — the numbers to tune call quality precisely.

- **Every call now logs a `[rtpqos]` line per leg when it ends** with the metrics
  that actually characterize audio quality: received/transmitted packet counts and
  packet loss, jitter and round-trip time, the negotiated codec, the call duration,
  the hangup cause, and Asterisk's **Media Experience Score** (rxmes/txmes, a
  0–100 MOS-like rating). Grep the add-on log for `[rtpqos]` to see, for any call,
  exactly what each end experienced. (As shipped this logged nothing: chan_pjsip
  needs `CHANNEL(rtcp,…)`, read in the `h` extension; fixed in 0.20.0.)
- **Both legs are captured.** A hangup handler is registered on the caller (before
  each Dial) and on the callee (via each Dial's pre-bridge gosub), so a room-to-room
  call reports both phones, an outbound call reports both your phone and the trunk
  leg, and an inbound call reports the provider leg and the answering handset.
- **No noise on calls that never connect** — a leg that carried no media (a
  ring-no-answer) is skipped.

The telemetry is read-only and off the call's critical path (it runs during
teardown), so it can't affect a call in progress; the existing toll-fraud transfer
guards are unchanged (verified: the added handler is a Dial *option argument*, not
a flag, so inbound legs remain `r`-only).

## 0.18.0

Observability and hardening from the audit.

- **A missed wake-up now tells you.** If a wake-up call can't be delivered (the
  phone stays busy or offline through its whole grace window), it used to be
  dropped log-only — invisible unless you were tailing the add-on log. It now
  raises a Home Assistant persistent notification naming the extension and time.
- **Room phones get an RTP watchdog.** If a call's media stalls mid-call — the
  Wi-Fi cordless drops off the access point, an analog port wedges — the channel
  is now torn down instead of leaving a dead-air call up forever and leaking the
  RTP port (the SIP trunk already had this; the room phones didn't).
- **Two config traps closed.** A trunk password containing `;` or leading/trailing
  whitespace (which Asterisk silently truncates, breaking registration with no
  obvious cause) is now rejected the same way room secrets already were; and an
  all-zero extension ("00"), which passes the digit check but is undialable, is
  rejected instead of silently never ringing.
- **Every voice AGI is belt-and-suspenders executable.** The announce, status, and
  wake-up-delivery scripts are now in the image's explicit `chmod +x` list too, so
  a dropped execute bit can't silently disable a feature.

## 0.17.0

Operator-console (TUI + browser) robustness, from the audit.

- **The console no longer garbles on a small window.** A line wider than the
  terminal is truncated to fit (colors preserved) and the whole board is clamped
  to the terminal height, so a 60-column or short window degrades gracefully
  instead of wrapping lines and scrolling the header off. Wide terminals are
  unchanged.
- **A single Escape now cancels.** Pressing Esc once to back out of connect /
  transfer / wake-up / lights used to do nothing until the next key — a lone Esc
  couldn't be told apart from the start of an arrow-key sequence, so it sat
  buffered. It's now flushed on the next idle tick (a normal terminal's
  escape-timeout).
- **A stalled browser tab can't lock everyone out.** A web-terminal peer that
  completed the WebSocket handshake then stopped reading used to block the bridge
  in `sendall` forever, leaking one of the five console sessions (and a telnet
  slot) until the add-on restarted — five such peers locked out all operators.
  Writes are now bounded and a stuck peer is reclaimed like any dead connection.

## 0.16.0

Correctness pass from a full-system audit — fixes voice mis-recognitions that
could take the wrong action, and a broken announce that failed silently.

- **Announcements (dial 46) no longer fail silently.** The configured speakers
  were two entity IDs that no longer exist in Home Assistant, and HA returns
  "success" for a play to a missing entity — so the operator said "announcing on
  the speakers" while nothing played. The default now points at the real speakers,
  the announce flow checks each configured speaker exists after recording and
  before playing (stale IDs are dropped and logged, and if none of them exists the
  caller hears an honest "the speakers are unavailable"), and `ha_client` logs
  every rejected HA call instead of swallowing it.
- **Directory (411) can't mis-dial a room when it mishears "list".** On a
  narrowband line whisper hears "list" as *lift* / *least* / *last* / *listing*,
  which used to clear the fuzzy room threshold and **connect a call to the wrong
  room**. Resolution now fails safe: an unambiguous room name wins, then cancel,
  then a (fuzzy) list request reads the directory, then a weak room match — a
  mis-hear reads the list or re-prompts, never dials. A room literally named
  "List"/"Cancel" is reachable again too.
- **Wake-up times parse the way people actually say them.** A leading filler word
  ("um seven thirty", "make it seven thirty", "around seven") no longer rejects a
  clearly-spoken time, and "quarter to one p.m." now resolves to 12:45 instead of
  00:45 (am/pm is applied to the target hour before subtracting).
- **Dial-a-status (45) tells the truth about the lights.** Lights Home Assistant
  can't reach are reported as *unavailable*, not silently counted as "off" — so a
  dead lighting network no longer says "all lights are off". A wedged sensor that
  reports `nan`/`inf` is treated as "no reading" rather than spoken verbatim.
- **Voice menus are less trigger-happy.** Asking the operator for a room no longer
  diverts to the lights flow just because the word sounds a little like "lights"
  ("flights" ≠ lights), a "Control Room" is no longer swallowed by home-control,
  and answering the status menu "power, thanks" serves power instead of hanging
  up. An explicit category ("the one about the weather") beats a bare "one/two".

## 0.15.0

Two voice additions: the operator now understands "wake-up call", and a new
**directory assistance** service at **411** looks up a room by name.

- **Say "wake-up call" to the operator.** Dial 0 and ask for a "wake-up call"
  (also "wake me up", "morning call", "set an alarm") and the operator hands you
  straight to the wake-up flow (dial-42) — no need to remember the number. The
  intent is matched as a whole phrase, so it won't fire on an unrelated sentence
  that merely contains the word "wake".
- **Directory assistance at 411.** Dial **411**, say a room name, and you hear
  its extension and get connected ("Kitchen, extension 11. Connecting you now.").
  Say **"list"** to hear the whole directory; **"goodbye"** to leave. Recognition
  reuses the resident whisper-server and the same validated room list as the
  operator, biased toward your room names for accuracy. The dial code is
  configurable (`directory_ext`, default `411`) and skips itself if it would
  collide with a room or another feature's extension.
- **Safe by construction.** The 411 flow never dials on its own — the AGI only
  proposes a room ext, and the `[directory]` dialplan re-validates it against the
  known-room allow-list before connecting, so a mis-recognition can't reach an
  outside number. When the trunk is on, the connect leg is pinned to the
  outbound-free `internal-xfer` transfer context (same toll-fraud guard as 0.13.2).
- **Feature-independent.** The shared rooms map is now staged whenever the
  operator **or** the directory is enabled, so turning the operator off no longer
  leaves 411 with an empty directory. The `list` re-prompt is capped so a noisy
  line can't loop.
- **Resident STT now covers every voice feature.** The whisper-server RAM gate
  previously listed only operator/wake-up/automation, so an install running only
  dial-a-status (45) or announce (46) fell back to the slow per-call `whisper-cli`.
  The gate now enumerates all six STT consumers (0/42/43/45/46/411) — each keeps
  the recognizer resident when enabled.

## 0.14.0

Voice recognition is now resident — the operator, wake-up, and automation flows
respond noticeably faster.

- **whisper stays loaded in RAM instead of reloading per call.** `switchboard-stt`
  used to spawn `whisper-cli` for every utterance, reloading the ~142 MB `base.en`
  model from disk each time (seconds of latency on every dial-0 / 42 / 43 step). A
  new supervised **`whisper-server`** (whisper.cpp's HTTP server) keeps the model
  resident on loopback `127.0.0.1:8126`; `switchboard-stt` POSTs the recording to
  it and gets a transcription back without the reload.
- **Fails safe, always.** If the server is down or still loading at boot,
  `switchboard-stt` falls back to the unchanged `whisper-cli` path (nothing
  depends on the server, so a crash-looping recognizer can never gate a call). A
  post-connect server hang returns empty so the caller's re-record loop handles
  it — the server-timeout + any fallback is budgeted to stay under the AGI's hard
  kill, never stacking a slow CLI run on top.
- **Least privilege + resource-aware.** Binds loopback only (never the LAN),
  runs as the unprivileged `asterisk` user, and idles (holding no RAM) when the
  new `stt_resident` option is off or when the operator, wake-up and automation
  features are all off (dial-a-status and announce then use per-call
  `whisper-cli`; 0.15.0 widened the gate).
- **One-flip rollback:** set `stt_resident: false` to idle the server and revert
  to exactly the old per-call `whisper-cli` behaviour, no other change needed.

## 0.13.2

Close a toll-fraud path: an outside caller transferred in can no longer dial out.

The v0.12.2 fix made the inbound trunk `Dial` `r`-only so an outside caller can't
invoke feature codes directly. But once a household member transfers that outside
caller to a room (or the operator), the caller could land on a leg where the
`##`/`*2` DTMF transfer feature is armed — and a transfer target used to resolve
in `[rooms]`, which carries the `9`-prefix outbound rule. So a transferred-in
caller keying `## 9 <number>` could place a call on the trunk (toll fraud). Three
complementary, defence-in-depth layers now close this, all gated on the trunk
being enabled (non-trunk installs render byte-identically):

- **Origin guard (version-independent hard stop).** The outbound rule refuses
  origination from the trunk endpoint itself: `CHANNEL(endpoint) == "trunk"` →
  Congestion. Doesn't depend on any transfer-context behaviour.
- **Internal-only transfer context.** A new `[internal-xfer]` context (literal
  room extensions + `0`→operator, and *no* outbound/`_X.` rule) is where all
  `##`/`*2` transfer targets resolve, stamped via the inherited
  `__TRANSFER_CONTEXT` on the trunk endpoint (birth-time) and before every armed
  Dial. Keying `## 9 <number>` matches nothing and the transfer fails cleanly.
- **REFER rejection on the trunk.** `allow_transfer = no` on the `[trunk]`
  endpoint blocks a provider-side SIP REFER. Room endpoints keep transfers, so
  the cordless/iPhone **Transfer button still works** to rooms/operator.

Legitimate internal transfers are unchanged — room↔room and to-operator `##`/`*2`
still work; a room dialing `9`+number directly is unaffected (transfer-context
only governs transfer-target resolution, never normal dialing). What's newly
blocked is `##`/`*2`-transferring an active call *out to a PSTN number* — never an
advertised feature, and itself a toll vector.

## 0.13.1

Call-audio tuning, the second batch from the deep audit (the call-path changes,
kept separate from the v0.13.0 control-plane fixes).

- **Adaptive jitter buffer on the inbound trunk leg.** Audio from the SIP trunk
  provider crosses the public internet (jittery); the LAN legs don't.
  `[from-trunk]` now sets `JITTERBUFFER(adaptive)` on the trunk channel before
  dialing the handset, so the answering cordless/FXS hears a de-jittered stream
  instead of choppy audio.
- **RTP watchdog on the NAT'd trunk.** `rtp_timeout = 60` / `rtp_timeout_hold =
  300` on the `[trunk]` endpoint tear a channel down if its media stalls
  (provider drops it, NAT pinhole closes mid-call) instead of hanging forever and
  leaking the RTP port. 60s (not 30) so one-way early media during the 30s inbound
  ring can't trip it before answer.
- **DSCP/QoS marking.** RTP audio marked EF and SIP signalling CS3 on the
  endpoints/transport, so the Wi-Fi cordless's voice gets WMM priority over bulk
  LAN traffic. Only helps if the AP honours DSCP (most do); zero-risk otherwise.

## 0.13.0

Performance + log/SD-card hygiene, from a deep multi-agent audit. Headline: the
operator console no longer hammers Asterisk's manager 24/7.

- **The console AMI poller now runs only while a client is connected.** It used
  to log into the manager, read status, and log off **every 3 seconds around the
  clock even with nobody watching** — ~28,800 login/logoff cycles a day. That
  churn filled the Asterisk log ring buffer (real call/error events scrolled out
  within ~2 minutes) and was constant SD-card write pressure on a Pi already
  prone to card wear. A `ClientGate` (threading.Condition, no lost-wakeup race)
  parks the poller with zero AMI traffic when no telnet or browser-terminal
  (console-web) client is attached, and wakes it on connect so the first frame
  is fresh. Idle console → zero churn.
- **`logger.conf` writes one channel, not two.** The redundant `messages =>` file
  duplicated every log line to the SD card (unrotated, read by nobody — the
  console stream already reaches the add-on log via journald). Dropped.
- **`cdr_csv` no longer loads.** It appended `Master.csv` to the SD synchronously
  per call for records nothing reads (VoIP.ms keeps the authoritative CDR).
- **`/api/status` has a short-TTL (2 s) cache.** An open dashboard refreshes
  every 4s and the transfer pre-check reads the same data; requests inside the
  TTL (extra browser tabs included) now reuse one AMI result instead of each
  opening their own session, though a rare concurrent miss still fetches on its
  own. Errors propagate uncached, so callers keep their fail-open handling.
- **Config-generator correctness:** a room/trunk secret containing `;` or
  leading/trailing whitespace is now rejected loudly (Asterisk would silently
  truncate it and break registration); a **disabled** clock no longer falsely
  blocks a wake-up code at the same ext; trunk `from_user`/`from_domain` are
  charset-validated (falling back to the validated username/host) like the
  other trunk fields.

## 0.12.7

Talking clock (dial 41): fuller military phrasing.

- **"&lt;hour&gt; &lt;minute&gt; hours, and &lt;n&gt; seconds", with "hundred" on the hour.**
  14:32:05 → "fourteen thirty-two hours, and five seconds"; 14:00:05 → "fourteen
  **hundred** hours, and five seconds"; 09:05:30 → "oh nine oh five hours, and
  thirty seconds". A :00 minute is spoken "hundred"; the seconds are now a plain
  cardinal ("five", "thirty", "zero") set off by the "hours, and" prompt so they
  no longer blend into the hour/minute groups.
- The words that don't exist in Asterisk's core-sounds ("hours"/"and"/"seconds")
  are two short espeak prompts (`sw-hours-and`, `sw-seconds`) in the same 8 kHz
  mono 16-bit format as the other prompts, though in espeak's voice rather than
  that of the operator and wake-up prompts; the number digits keep the
  professional recorded voice. `clock_speak` and its 400-case test sweep were
  updated to the new phrasing.

## 0.12.6

Fancier talking clock (dial 41): 24-hour time, with seconds, on a loop.

- **"At the sound of the tone, the time will be &lt;HH MM SS&gt;" &lt;tone&gt;, repeating
  until you hang up.** The clock now speaks 24-hour ("military") time including
  seconds and loops, instead of announcing the 12-hour time once and hanging up.
- **Clean military readout, no `SayUnixTime` quirks.** Each field is spoken as a
  natural two-digit group — 14:32:05 → "fourteen, thirty-two, oh five"; 09:05:00
  → "oh nine, oh five, oh oh". The old `SayUnixTime` 24-hour format was avoided
  because its minute specifier says "o'clock" for :00 and its seconds support is
  version-dependent. The readout is a small AGI (`switchboard-clock.agi`) over a
  pure, unit-tested sequencer (`clock_speak.time_actions`) that emits only the
  digit sound files Asterisk ships (there are no "hours"/"minutes"/"seconds" word
  files), so the exact spoken sequence for any time is testable without a phone.
- The loop lives in the dialplan, so hanging up simply ends the call. New espeak
  preamble prompt `sw-at-sound-tone` (same format as the existing prompts).

## 0.12.5

Dial-43 lights: saying "list" now actually lists the rooms/lights.

- **Command words are now in the recognizer's bias.** Whisper was primed with
  only the area/light names, so a spoken "list" had no prior and came back as a
  sound-alike ('Left', 'Lift' — observed live) that matched nothing and burned
  the caller's retries. Every stage's bias now includes its command words
  ("list", "cancel"; the action stage — which had **no** bias — gets
  "turn on turn off cancel").
- **Fuzzy intent fallback fixed for 'list'.** The 0.8 similarity cutoff
  rejected the docstring's own example ("lest" scores exactly 0.75). Intents
  that *act* on the house (on/off/cancel) keep the strict 0.8; the benign
  'list' (speaks options, re-prompts, never acts) accepts 0.75, catching the
  live mishears lift/lisp/lest. A lone "left" also maps to list ('left' vs
  'list' is only 0.5 — too far for any sane ratio) — single word only, so
  "left hallway" stays matchable as a real area/light name, and "lamp" is
  untouched (real light names must stay selectable).

## 0.12.4

Operator polish for outside callers, from a packet-level audit of the inbound
call path (which came back healthy end-to-end: continuous 50 pkt/s caller
audio through answer → hold → transfer → operator, speech recognized and
connected on every attempt).

- **Operator listens with more patience.** The recording window is now 10 s
  with a 4 s silence cutoff (was 7 s / 3 s). An outside caller who hesitates
  after the beep — cell latency, unfamiliar flow — no longer gets cut off
  before speaking (a too-early cutoff transcribes as silence and reads as
  "extension not found").
- **Recording diagnostics.** The operator logs each recording's byte size
  (`[operator] rec attempt=N bytes=B`) before transcription; the WAV itself is
  deleted after STT, so this breadcrumb is what distinguishes "caller said
  nothing" from "audio never arrived" after the fact.
- **MWI-clear is gated on room callers.** Dial-0 from an outside line (via
  transfer) ran an MWI clear against the external caller ID — a guaranteed
  failure plus a queued replay. It now runs only when the caller is a
  configured room ext.

## 0.12.3

Inbound calls failed outright ("Channel not available") — fixed by keeping the
router's NAT pinhole open.

- **Trunk re-REGISTER every 120s instead of the 3600s Asterisk default.** The
  VoIP.ms CDR showed inbound calls dying at the provider with `Status is
  'Channel not available' / Failover due to 'Unreachable' status` — the INVITE
  never reached Asterisk (nothing in our logs). Cause: the REGISTER is the only
  outbound traffic that holds the router's UDP NAT pinhole open (trunk qualify
  is deliberately off because VoIP.ms drops OPTIONS), and an hourly REGISTER
  leaves the pinhole closed ~55 minutes of every hour, so the provider's
  reachability pings get dropped and it marks the line dead. Especially bitten
  after a power-event router restart clears the NAT table. `expiration = 120`
  (VoIP.ms's own NAT guidance and their accepted minimum) keeps the path warm
  and the provider's reachability view fresh.

## 0.12.2

Inbound trunk calls no longer connect oddly on the cordless, plus a startup
log-noise fix surfaced while reviewing the logs.

- **Inbound calls: no more accidental transfer-to-operator (the reported bug).**
  An incoming call rang the cordless, connected, then mid-call the caller was put
  on hold and blind-transferred to the operator ("goodbye", hang up). Cause: the
  inbound `Dial()` carried the `t`/`T` flags, which arm Asterisk's in-call DTMF
  transfer codes (`##`/`*2`) for **both** parties — so the answering phone could
  accidentally `##` the caller away, and, worse, the **outside caller** (`T`)
  could invoke feature codes and reach the internal dialplan (a toll-fraud /
  dialplan-injection path). The inbound `Dial()` now uses `r` only. SIP phones
  still transfer intentionally via their own Transfer button (SIP REFER, which is
  independent of these flags).
- **Feature-code flags are now scoped by trust, never armed for a PSTN party.**
  Room-to-room and operator Dials keep `tT` (both ends internal); the **outbound**
  trunk Dial drops `t` (the far PSTN callee can't invoke our codes) but keeps `T`
  (our caller still may transfer).
- **Silenced ~50 ALSA errors per startup.** With no sound card in the container,
  the ALSA/console channel drivers spammed `cannot find card 0` / `Unknown PCM
  sysdefault` at every boot. `modules.conf` now `noload`s `chan_alsa.so` /
  `chan_console.so` — this PBX is PJSIP/RTP only.

Note: the offline iPhone (ext 20) still logs one harmless `invalid URI … No route
to destination` per inbound call for its own leg while the reachable phones ring;
it clears once that softphone registers. An earlier cut of this release gated the
ring group on `DEVICE_STATE` to suppress that line, but adversarial review found
it could also drop a *registered* WiFi cordless from a call after a single missed
`qualify` keep-alive — so the gate was removed in favor of the harmless log line.

## 0.12.1

Security sweep: resolve all open CodeQL code-scanning alerts.

- **`/announce` route: realpath containment** (py/path-injection ×2). The name was
  already regex-validated; the resolver (`safe_announce_path`) now ALSO resolves
  via `realpath` and requires the result to stay inside the announce directory —
  two independent layers against traversal/symlink escape.
- **Generated configs no longer world-readable** (py/clear-text-storage ×2
  hardening). `write()` creates every generated config **0640 root:asterisk from
  the first byte** (`os.open` with mode — no umask window), and re-pins the mode on
  rewrite; same for `/run/switchboard/ami.env` (now group-readable by the asterisk
  user, which the dialplan-spawned AMI consumers needed anyway). Plaintext secrets
  in pjsip.conf/manager.conf remain — Asterisk requires them — documented and
  dismissed with justification.
- **Test regex swap** (py/bad-tag-filter). The JS-parse test extracts our own
  template's `<script>` block by string slicing instead of an HTML-ish regex.

## 0.12.0

Phone->speaker announce now plays on the **ecobee** speakers, bracketed by a
station/airport-style **chime**.

- **Chime + message + chime, as one seamless clip.** Dial 46, record your message;
  the add-on builds a single WAV — a bell "attention please" chime, your spoken
  message, then the chime again — and plays it via `media_player.play_media`. One
  file means no cross-file timing races on AirPlay.
- **Targets the ecobees** by default (`media_player.hallway_thermostat`,
  `media_player.guest_hallway_thermostat`) — configurable via `announce_players`.
- The combined WAV is served to the media players over the LAN by the webui on a
  single **`/announce/<name>.wav`** route, exempt from the ingress guard but
  strictly name-validated (no path traversal, `*.wav` only, ephemeral files).
- New `webui/announce_audio.py` (stdlib sine-synth chime + espeak-ng message +
  WAV combiner); `/run/switchboard/announce` staged asterisk-writable.

## 0.11.2

Dial-a-status menu now **loops back to the menu** after each answer instead of
hanging up.

- After speaking power / weather / house, it asks *"Anything else? Say power,
  weather, house, or goodbye"* and keeps going until you say **goodbye** (or the
  line goes quiet) — no more redialing for a second status. Capped at 8 queries
  as a safety stop.

## 0.11.1

Announce UX + a console boot-crash fix, from testing the new voice features.

- **Phone→speaker announce now retries and is more patient.** A test call recorded
  empty (`transcribe heard=''`) because the caller paused after the tone and the
  3-second silence detector ended the recording before they spoke — and the AGI was
  single-shot. It now gives **two tries** with a clearer prompt ("After the tone,
  say your announcement") and a longer, more forgiving window (12 s, 4 s silence).
- **Operator console no longer crashes on boot with an empty `CONSOLE_PORT`.**
  `int('')` raised `ValueError` (s6 restarted it, so it recovered) — now falls back
  to 2300 cleanly.

## 0.11.0

Three Home-Assistant-integrated voice features — pick up any phone and talk to
your house.

- **Dial-a-status voice menu (dial 45).** *"Status menu. Say power, weather, or
  house."* — then hear live state spoken back: **power** (grid up/down, home
  battery %, hours of runway, solar coverage — from your EcoFlow), **weather**
  (fetched from the National Weather Service for the home's coordinates; no HA
  weather entity required), or **house** (thermostat temps + how many lights are
  on). Rotary-safe (voice, whisper.cpp STT).
- **Smart wake-up.** Your dial-42 wake-up now also fires a configurable HA
  **scene** (`wakeup_scene`), reads today's **weather**, and — if you add a
  calendar to HA — your **next event** (`wakeup_calendar`). All optional and
  degrade gracefully; the greeting + time always play.
- **Phone → HA speakers (dial 46).** Record a short message and it plays out to
  your chosen media players (HomePod, Family Room Soundbar, Garage, …) via your
  local Piper TTS — an intercom from any handset to the whole house.

New config: `status_enabled`/`status_ext` and `announce_enabled`/`announce_ext`
(dial codes 45/46, collision-checked like the others), `announce_players` +
`announce_tts_engine`, and `wakeup_scene` / `wakeup_weather` / `wakeup_calendar`.
Feature settings are staged to an asterisk-readable
`/run/switchboard/features.json` (the AGIs run as the asterisk user and can't
read root-only `/data/options.json`). `ha_client` gains generic `get_state` /
`call_service` (allow-listed domains) / calendar / location helpers; new
`weather.py` (NWS), `ha_reports.py` (spoken read-outs), and a shared
`agi_speech.py` for the voice flows.

## 0.10.4

Make the wake-up UI clearer and less busy.

- **Wake-up list rows redesigned.** Each pending wake-up is now a clean card row:
  **room name** on the left, the **time + when it rings** (`6:00 AM · tomorrow`) on
  the right, then Cancel — instead of the old cramped `⏰ Name … 6:00 AM Cancel`
  with a big empty gap. The "when" (today / tomorrow / weekday) is new, so it's
  obvious when the call actually fires.
- **Card wake-up box is labelled.** The per-room time field gets a ⏰ prefix and a
  tooltip so it reads as "set a wake-up", not a stray empty box.
- **Friendlier empty state** that points to both ways to set one (the ⏰ box on a
  card, or dialing 42).

## 0.10.3

Tidy up the per-room cards on the dashboard.

- **Even button grid.** The action buttons were a wrapping flex row, so in narrow
  cards they stacked onto uneven lines (Test ring full-width, Connect + a lone icon
  wrapping, etc.). They're now a clean 2-column grid — every button the same width,
  aligned, with over-long labels ellipsised instead of blowing out the column.
- **No more mystery icons.** The bare-emoji buttons are fully labelled: `📵 Hang up`,
  `↪ Transfer`, and the message-waiting toggle reads `✉ Message` / `✉ Clear` (was a
  lone `✉`).
- **Roomier cards.** Bumped the card min-width 180→215px so the labelled controls
  fit and the grid shows fewer, wider cards per row.

## 0.10.2

Fix the Lights section being unreadable in dark mode.

- The room cards, the lights **area cards**, and the wake-up time input all paint
  their background from `var(--card)`, but the dark-mode override set `--card` only
  on `.card` — so the lights cards (`.areacard`) stayed **white**, with the page's
  light text on top → unreadable. Moved `--card` onto `body` in the dark block so
  every card-like surface inherits the dark value.
- Added a regression test asserting dark mode sets `--card` at a scope the lights
  cards inherit.

## 0.10.1

Fix the dashboard (GUI) going blank — a JavaScript syntax error blanked the whole
page.

- The transfer prompt was written `prompt('Transfer call to which room?\n' + ...)`
  in the Python source. The dashboard JS lives in a regular (non-raw) Python
  string, so that `\n` became a **real newline inside a single-quoted JS string
  literal** — a syntax error that aborted the entire inline `<script>`, so nothing
  rendered. Escaped it to `\\n` so the browser gets a proper `\n`. (Latent since
  the transfer button landed in 0.9.7; surfaced the first time the GUI was opened.)
- Added a regression test that parses the rendered dashboard `<script>` with
  `node --check`, so a bare newline in an embedded-JS string can't ship again.

## 0.10.0

Remove HD/Opus support entirely — Switchboard is now **G.711 µ-law only**, and the
codec is no longer configurable.

- **Removed the `codecs` option** (config + schema). Every endpoint — rooms and the
  trunk — is hard-pinned to `allow = ulaw` in the generated `pjsip.conf`, so no
  call can negotiate anything but G.711 µ-law and nothing ever transcodes.
- **Dropped the Opus codec** from the image build (no `asterisk-opus` package) and
  removed the `codec_allow` / `KNOWN_CODECS` / `DEFAULT_CODECS` machinery from the
  generator. Simpler and one-codec-clean, as intended.
- The per-call codec indicator on the dashboard/console stays — it now simply
  always reads "µ-law", a live confirmation that the pin is working.
- Docs updated (§9). Note: a phone must still *offer* G.711 µ-law (PCMU); a device
  configured to offer only a non-µ-law codec would have no common codec.

## 0.9.9

Default the whole system to **G.711 µ-law only** — no transcoding, anywhere.

- The shipped `codecs` default is now just `ulaw` (was `ulaw, alaw, g722, opus`),
  and the generator's fallback matches — so every room endpoint renders
  `allow = !all,ulaw`. Combined with the already-µ-law-only trunk, every call
  (analog FXS port, cordless, softphone, and the PSTN trunk) negotiates G.711
  µ-law with no transcode, regardless of what codec order a phone advertises —
  enforcement is server-side at the Asterisk endpoints.
- Extra codecs are not removed, just off by default: set the `codecs` option
  (e.g. `["ulaw", "g722"]`) to re-enable wideband for internal SIP-to-SIP calls.

## 0.9.8

Fix the voice **wake-up** (dial 42) and the dial-0 **MWI auto-clear**, which both
crashed instantly with a permission error.

- **Root cause.** The wake-up store (`/data/wakeups.json`) and MWI store
  (`/data/mwi.json`) live in `/data`, which only **root** can write — but the
  dial-42 wake-up AGI and the dialplan's `System(switchboard-mwi clear …)` run as
  the **`asterisk`** user (Asterisk drops privileges). So the very first store
  touch raised `EPERM` on the `.lock` file, the AGI's `except` set the result to
  "none", and the dialplan skipped straight to "no wake-up → goodbye → hang up"
  **with no pause to speak a time**. (Found in the add-on log: `[wakeup] fatal:
  [Errno 13] Permission denied: '/data/wakeups.json.lock'` and the matching
  `'/data/mwi.json.lock'`.)
- **Fix.** Both stores now live in a dedicated **`/data/state/`** directory created
  by the init step, owned by the `asterisk` user and **setgid + group-writable**, so
  the root services (scheduler, webui) and the asterisk-user processes can all
  read/write them. The lock + JSON files are pre-created group-writable, and each
  atomic write re-applies `0664`, so neither user can lock the other out across the
  flock + temp-file-rename. A pre-existing `/data/{wakeups,mwi}.json` is migrated in.
  `/data/options.json` (which holds the SIP secrets) stays root-only.
- **Defence in depth.** The wake-up AGI no longer aborts before recording if the
  store *read* hiccups — it degrades to the "say a time" prompt so the caller always
  gets their pause for input.

## 0.9.7

One-touch operator call transfer from the GUI dashboard and the TUI console.

- **Transfer an active call from the dashboard.** A room that's on a call now
  shows a ↪ Transfer button: pick a destination room and the *other* party (the
  outside caller, or whoever the room is talking to) is handed off there while
  the original handset drops out. Implemented as an AMI `Redirect` of the FAR
  leg into the `[rooms]` dialplan at the chosen extension — a blind transfer.
- **Transfer from the TUI too.** The console gains a `T` key mirroring the
  dashboard: press `T` on an on-call room, then pick a destination with ↑↓ and
  Enter (Esc cancels) — the same modal target-pick gesture as `C` Connect.
- **Guarded to room extensions only.** The transfer target is validated against
  the configured room set on both the API and the AMI engine, so a redirect can
  only ever land on a known room's `_X.` pattern — never the trunk's outbound
  `_9.` pattern (no transferring a call out to the PSTN). The channel name is
  CRLF-rejected before it reaches the manager socket, as with hang-up.
- **Picks the right party in a ring group.** When an inbound trunk call rings
  more than one room (e.g. cordless **and** iPhone), the call is one bridge with
  the outside leg plus a ringing leg per room. Transfer now always hands off the
  *outside* leg (preferring the trunk/answered leg, skipping a same-ext sibling)
  so it can never accidentally redirect a sibling ringing handset instead of the
  caller — and the redirected leg matches the "↔ Outside" label on the card.
- **Refuses a transfer to an offline room** (both UIs and the API), so a redirect
  can't silently drop the caller onto an unregistered extension.
- This complements the per-device transfer methods already available: analog
  FXS phones use the DTMF feature codes (`##`/`*2`) from v0.9.6, and SIP phones
  (cordless, iPhone) use their own native Transfer button (SIP REFER).

## 0.9.6

Inbound ring-group, analog call-transfer, and an AMI-churn fix from the audit.

- **Inbound ring group.** `trunk.inbound_ext` now accepts a comma-separated list
  (e.g. "19,20") so an incoming outside call can ring the cordless **and** the
  iPhone softphone together (Dial(PJSIP/19&PJSIP/20)). A single ext and empty
  (=all rooms) work exactly as before; a typo'd/non-room entry is dropped+logged,
  and a fully-invalid list falls back to ringing the whole house.
- **Analog call transfer (features.conf).** The FXS phones have no transfer
  button, so a generated features.conf gives them in-call DTMF transfer codes —
  blind `##`+ext, attended `*2`+ext — armed by the Dial t/T flags already in the
  dialplan. SIP phones (cordless, iPhone) keep using their own Transfer button
  (SIP REFER, native to chan_pjsip).
- **Codec read no longer multiplies AMI sessions during a call** (audit MEDIUM).
  `codecs_for_channels` previously opened one connect/login/logoff PER active
  channel on top of the status bundle — so a 2-leg call tripled the AMI logins
  every poll, re-introducing the churn v0.9.3 removed exactly when busiest. It now
  multiplexes all the codec Getvars over ONE login (ActionID-keyed), with a
  response-based terminator. Idle polls still do zero codec AMI work.

## 0.9.5

Show the active-call codec on the per-room tiles too (not just the calls list).

- The room card / console row for a phone on a call now appends its live codec —
  "↔ Outside · µ-law" — so you can see at a glance which codec each handset is on,
  with a transcode showing as a slashed value ("G.722/µ-law"). The codec was
  already carried in `by_ext`; this just surfaces it on the tile (`call_codec`).
  No new AMI work.

## 0.9.4

Show the live codec on active calls — so "is this call µ-law?" is verifiable.

- **Per-call codec on the dashboard and operator console.** Each active call now
  reads the codec its legs negotiated (via AMI `Getvar CHANNEL(audioreadformat)`)
  and shows it, e.g. "📞 Cordless ↔ Outside · Talking · µ-law". One value means
  no transcoding; two (e.g. "G.722/µ-law") reveals a transcode at a glance.
- Uses only the `call` privilege the AMI account already holds — NOT the
  deliberately-withheld `command`/CLI class, so the security boundary is unchanged.
- Read **only while a call is up** (no active channels → no extra AMI work), so
  the idle-poll churn reduction from 0.9.3 is preserved.
- `/api/status` calls (and the console board) gain a `codec` field; tests cover
  the Getvar value parse, the no-transcode vs transcode summary, the idle no-I/O
  path, and the CRLF/empty-channel injection guard.

## 0.9.3

Quiet the Asterisk manager log; cut AMI connection churn.

- **One AMI session per status poll instead of three.** The dashboard and the
  operator console each read endpoints + contacts + channels every refresh, and
  each `get_*` opened its own connect→login→logoff cycle — so a steady stream of
  "Manager 'switchboard' logged on/off" / `SuccessfulAuth` events filled the log
  (~8 every 1.5s). New `ami.get_status_bundle()` runs all three list actions over
  a single connection (one login, one logoff), with the read terminated only once
  every action's own `...Complete` has arrived (matched by ActionID, so a spoofed
  field value or an unrelated action can't end it early). The web `/api/status`
  and the console poller both use it.
- **Console board poll slowed 1.5s → 3s.** Registration/call state changes on the
  order of seconds and operator actions refresh immediately, so this is invisible
  in use but roughly halves the remaining poll rate. Net effect ≈ 6× fewer AMI
  connections.
- No behavior change to the dashboard, console, MWI, paging, or originate paths;
  the stateless `/run/switchboard/ami.env` fallback for dialplan-spawned consumers
  is untouched.

## 0.9.2

Fix intermittent outbound "Service Unavailable" on the SIP trunk.

- **Stop qualifying the trunk's static contact.** VoIP.ms does not reliably answer
  OPTIONS keep-alives, so Asterisk's qualify would flap the trunk contact to
  "Unavailable" — and PJSIP then refuses to route outbound calls to it, so
  `Dial(...@trunk)` fails with **503 "Service Unavailable"** even though the
  registration (and therefore *inbound* calling) stays perfectly healthy. The
  trunk AOR now sets `qualify_frequency = 0`; inbound liveness is covered by the
  periodic re-REGISTER instead. Room AORs still qualify (LAN ATAs answer OPTIONS
  fine) — this is a trunk-only change.

## 0.9.1

Fix outbound calling on the SIP trunk (regression caught on 0.9.0's first live use).

- **Outbound dialplan was emitted into the wrong context.** The `_9.` outbound
  rule and the toll-fraud blocks were appended after the feature contexts, so they
  landed in `[automation]` instead of `[rooms]`. With no `_9.` in `[rooms]`, a
  dialed outside number fell through the catch-all `_X.` room pattern, didn't match
  a known room, and hit `Congestion` — which phones report as **"Service
  Unavailable"**, and no call ever reached the carrier. Outbound rules now render
  inside `[rooms]`, where the literal-`9` patterns out-prioritize `_X.`; inbound
  stays in its own `[from-trunk]` context. Inbound calling was unaffected.
- Tests now assert the *context* each dialplan rule lives in (not just that it
  exists), so this can't regress silently.

## 0.9.0

Outside-line (SIP trunk) refinements for clean, low-latency PSTN calls.

- **Trunk pinned to G.711 µ-law.** The outside line is the PSTN — always
  narrowband — so the trunk endpoint now advertises `ulaw` only (`disallow=all`).
  The provider can no longer negotiate a wideband codec and force a transcode
  against the analog FXS phones (which only adds latency, never quality). HD
  codecs (G.722/Opus) stay available for internal SIP-to-SIP calls between the
  cordless/desk phones.
- **Configurable inbound destination.** New `trunk.inbound_ext` routes an
  incoming call to a single room (e.g. the cordless phone) instead of ringing the
  whole house. Empty (default) keeps the ring-everyone behavior; an ext that
  isn't a configured room is ignored (rings all) and logged.

## 0.8.3

MWI stutter tone now works — switch from `res_mwi_external` to `PJSIPNotify`.
Live testing proved `res_mwi_external` (the `MWIUpdate` action) is **not built
into the Alpine Asterisk package** ("Invalid/unknown command: MWIUpdate"). The
message-waiting indicator is now delivered the portable way: `ami.set_mwi` sends
an unsolicited `message-summary` NOTIFY to the room's contact via **`PJSIPNotify`**
(`res_pjsip_notify`, part of the core PJSIP stack), using on/off templates
generated into `pjsip_notify.conf`. Endpoints no longer carry `mailboxes=`
(unused without res_mwi_external); `modules.conf` loads `res_pjsip_notify` instead.
The Grandstream still needs its "MWI → stutter tone" port setting for the audible
tone (DOCS §4.2).

## 0.8.1

Attempted fix for the message-waiting (MWI) stutter tone, found by live testing
v0.8.0, where `MWIUpdate` was rejected. The theory was that Asterisk's
`res_mwi_external` **declines to load while `app_voicemail` is loaded** (they
both own a mailbox's MWI), and the stock autoload loads `app_voicemail`. The
add-on now generates `modules.conf` that noloads the voicemail apps (we run no
voicemail) and explicitly loads `res_mwi_external` + `res_mwi_external_ami` (and
`app_confbridge`/`app_page` for the page intercom). This did not fix it:
`MWIUpdate` was still rejected, and 0.8.3 found `res_mwi_external` is not built
into the Alpine package. Side effect: the generated `modules.conf` replaces the
curated 0.1.3 file at every start, so its noloads (`chan_alsa`, `chan_console`,
`chan_dahdi`, the ADSI modules and the SQLite CDR/CEL backends) no longer apply;
`chan_alsa`/`chan_console` were noloaded again in 0.12.2.

## 0.8.0

Operator superpowers — voice home-automation, a full-featured web dashboard,
a house-wide page intercom, and message-waiting stutter tones.

- **Control your lights by voice.** Dial **0** and say "automation" (or dial
  **43**) → say a room → say a light → hear its state → say "turn it on/off".
  It reads the live state and toggles it through Home Assistant. Offline
  throughout: whisper for listening, **espeak-ng** for speaking the light names,
  state and lists (no cloud, no canned-prompt-per-light). The add-on now uses
  the Home Assistant Core API (`homeassistant_api: true`) via the Supervisor
  proxy with its own token — no separate credential.
- **The web dashboard caught up to the console.** Each room card can now
  **connect** two rooms, **hang up** a call, **set/cancel a wake-up**, and toggle
  a **message-waiting** indicator; plus a **Page all** button and a **Lights**
  panel (grouped by room, on/off toggles). The operator console (telnet/browser
  TUI) gained the matching **P** page-all, **M** message, and **L** lights keys.
- **Page all — a house-wide intercom.** Press **P** in the console / **Page all**
  in the dashboard (or dial **44** from any phone): every phone rings and whoever
  answers joins one shared intercom (Asterisk ConfBridge / `Page`).
- **"You have a message" stutter tone (MWI).** The operator can flag a room
  (TUI **M** / dashboard ✉) so its phone gives the classic **stutter dial tone** —
  "call the operator". It **clears automatically** when that room dials 0, and the
  ✉ badge persists across restarts (re-asserted on startup). Requires the
  Grandstream's "MWI → stutter tone" setting (see DOCS §4.2; one-time per port).
- New options: `automation_enabled`/`automation_ext` (43), `page_enabled`/
  `page_ext` (44), `mwi_enabled`. No change to existing room/trunk config.
- New shared modules (`ha_client`, `mwi_store`) + CLIs (`switchboard-tts`,
  `switchboard-mwi`); all pure logic unit-tested (suite 260 → 495 checks).
  Built as five parallel workstreams, then hardened by a five-dimension
  adversarial review (10 findings fixed, incl. restart MWI-replay, the offline
  "Unassigned"-area voice path, and operator-answer latency).

## 0.7.0

Bigger, centered board — the operator console no longer sits jammed in the
top-left of a large terminal.

- **Larger text in the browser terminal:** the xterm.js font goes 14 → 18px, so
  the board reads comfortably on a full-size screen / the HA sidebar panel.
- **Centered board:** the roster is small (8 rooms), so on a wide terminal it
  used to float in the top-left with a big empty void. `render` now centers the
  whole board — horizontal indent + vertical padding sized from the terminal's
  NAWS dimensions — so it sits balanced with even margins. Falls back to no
  padding on a terminal too small to center into (never pushes content
  off-screen). Helps the telnet console too, not just the browser.
- New pure helpers `vis_width()` (ANSI-stripping, wide-glyph-aware column count)
  and `center()`, both unit-tested (test_console.py: 64 checks).

## 0.6.1

Cosmetic: the wake-up entry hint read `⌫ deletes`, but the backspace glyph
(U+232B) has no character in the browser terminal's font and rendered as a
circled-×. Replaced it with plain text — `Backspace deletes`. Caught by
in-browser testing; no behavior change.

## 0.6.0

Set wake-up calls right from the operator console (telnet + browser) — plus a
help overlay and a live time preview.

- **Set a wake-up in the TUI:** select a room and press **W**, then *type* a
  time — `7:30`, `quarter past six`, `0730`, `noon`, `nineteen thirty` (the same
  forgiving parser the dial-42 voice flow uses, so the two paths can never
  disagree). Enter sets it; the board reads back the 12-hour time and whether
  it's today or tomorrow. Press **W** on a room that already has a wake-up to
  edit it (its time is pre-filled); **X** still cancels. Esc aborts with nothing
  written.
- **Live preview while typing:** as you type, the prompt shows the parser's
  reading (`→ 7:30 AM`) so a mistyped time is obvious before you commit.
- **Help overlay:** press **?** for a one-screen key reference.
- This is the TUI's first text-entry mode, which needed two small enabling
  fixes: `parse_input` now recognizes Backspace/Delete (the web terminal sends
  `0x7f`), and **q**/**Q** quit from anywhere except the wake-up time field — a
  literal `q` while typing a time (e.g. "quarter") stays text (Ctrl-C is always
  a hard exit).
- No new options, services, or dependencies. Wake-ups set in the TUI are
  delivered by the existing scheduler exactly like voice-set ones.

## 0.5.0

Operator console in the browser — a sidebar web terminal.

- **New `console-web` service** serves the existing operator console TUI in a
  browser via **xterm.js** (vendored offline, no CDN). It's a tiny stdlib-only
  HTTP + WebSocket server (no new pip deps; the add-on is musl) that bridges your
  browser to the telnet operator console on the host: WebSocket ⇄ telnet,
  answering/stripping the console's IAC negotiation so only clean ANSI reaches
  the page, forwarding keystrokes, and mapping the terminal's resize to a telnet
  NAWS subnegotiation. Reachable on the LAN at `http://<ha-host>:8100/`.
- **Add it to the Home Assistant sidebar** with a `panel_iframe` ("Switchboard
  TUI") — see DOCS §7. The Ingress UI (`:8099`) is unchanged.
- New options `console_web_enabled` (default true) and `console_web_port`
  (default 8100). The web terminal idles if the operator console is disabled.
- Same LAN-trust posture as the telnet console (unauthenticated; can
  ring/connect/hang up). Session-capped, and turn-off-able via the new option.

## 0.4.1

Old-style speaking clock. The talking clock (dial 41) now announces "At the
tone, the time will be …" followed by a clean 1 kHz pip — the classic
speaking-clock cadence — instead of a plain "The time is …". New `sw-at-the-tone`
prompt + a generated `sw-tone` pip.

## 0.4.0

Wake-up calls — set by voice, delivered on schedule.

- **Request by voice:** dial **42** (`wakeup_ext`) and *say* the time — "seven
  a.m.", "six thirty", "quarter past seven", "noon". Rotary phones can't key in
  digits mid-call, so it uses the same offline whisper STT as the operator, with
  a forgiving spoken-time parser; it reads the time back to confirm. Say a new
  time to change it, or "cancel" to clear it.
- **Delivery:** a new `wakeup-scheduler` service rings the room at the set time
  (AMI Originate into a `[wakeup-deliver]` dialplan) and speaks "Good morning,
  this is your wake-up call, the time is …". One-shot, with a grace window so a
  brief outage can't fire a stale wake-up at the wrong hour. `wakeup_ring_seconds`
  controls how long it rings (default 60).
- **See & cancel anywhere:** pending wake-ups show on the web dashboard and the
  telnet console, each cancelable there (or by dialing 42 and saying "cancel").
- Pure, unit-tested cores (`wakeup/timeparse.py`, `wakeup/store.py`) +
  `tests/test_wakeup.py`. Stored in `/data/wakeups.json` (survives restarts).
- Timezone auto-detect now also tries the Supervisor IP (`172.30.32.2`) so it
  works on this host-network add-on (otherwise set `timezone` explicitly).

## 0.3.1

Talking clock + a real local timezone.

- **Talking clock:** dial **41** (configurable `clock_ext`) and hear the current
  local time — "The time is eight oh five p.m." Uses Asterisk `SayUnixTime`.
- **Local timezone:** the add-on container runs in UTC, which made the console
  clock (and anything time-based) wrong. The init step now resolves a zone —
  explicit `timezone` option, else the Home Assistant timezone (auto-detected via
  the Supervisor), else UTC — and points `/etc/localtime` at it, so Asterisk and
  the operator console both read local time. `tzdata` is now bundled.
- **Core sounds:** Asterisk's core English sound files (digits + time words) are
  now included — needed by `SayUnixTime`/`SayNumber` (and the upcoming wake-up
  calls). µ-law, matching the analog path.
- New options: `timezone`, `clock_enabled`, `clock_ext`. Lays the groundwork for
  wake-up calls (v0.4.0).

## 0.3.0

Add a **telnet switchboard operator console** — a live TUI for working the
board like a cord-board operator.

- **Connect over telnet:** `telnet <host> <port>` (default **2300**,
  `console_port` / `console_enabled` options). A raw-TCP ANSI TUI — no client
  install, works from any terminal.
- **Live board:** every room with real-time status — ● Registered, ○ Offline,
  ◐ Ringing, ◉ On call ↔ *peer* — plus an Active-calls panel ("Kitchen ↔
  Office · 02:14"), refreshed ~1.5 s.
- **Operator actions:** **R** ring/page the selected room, **C** connect two
  rooms (rings A, then dials B via the room dialplan), **H** hang up the
  selected room's call, **↑↓ / j k** select, **Q** quit. Connect/ring/hangup go
  through the same room-validated AMI helpers as the web button, so the console
  can't place an outside call.
- Implemented in Python stdlib (telnet IAC negotiation, NAWS resize,
  frame-hash anti-flicker, alt-screen) as a new s6 `operator-console` service,
  reusing the `webui/ami.py` engine. New `connect_extensions` / `hangup_channel`
  AMI helpers + `tests/test_console.py`.
- **Security note:** like the EcoFlow telnet console, this is **unauthenticated
  on the LAN** and performs call-control (ring/connect/hang up) — so it assumes a
  trusted home network. It's hardened to that scope: connect is validated against
  the configured room set (never the trunk's outbound pattern, even with a trunk
  enabled), sessions are capped (5) and idle-timed-out (15 min), and the bind is
  configurable via `console_bind` (set `127.0.0.1` to keep it host-local, or
  `console_enabled: false` to turn it off).

## 0.2.8

Make the dashboard interactive and call-aware.

- **Test-ring button per room:** each phone card has a 🔔 **Test ring** that
  places a one-cycle ring to that extension (AMI `Originate` → a short
  `sw-test` prompt if you pick up). The button is disabled for offline phones
  and shows "Ringing…". The originate is constrained server-side to ringing a
  *known room ext* with a fixed `Playback` — it can never dial an outside line —
  and the AMI account's new `originate` privilege is paired with `system` for
  that (still no `command`/CLI).
- **Readable call details:** the "Active calls" list now shows who's talking to
  whom by room name — "Kitchen ↔ Office", "Garage ↔ Outside (+1…)", or
  "Kitchen → Operator" — with state (Ringing/Talking) and duration, grouped per
  call via Linkedid instead of dumping raw channel names.
- **Per-card "talking to":** a busy room's card shows its current peer
  (↔ Office / ↔ Outside / ↔ Operator) and the live call state.
- New `POST /api/ring/{ext}` (Ingress-only, validates the ext); new
  `summarize_calls`/`channel_ext` helpers + test coverage in `tests/test_webui.py`.

## 0.2.7

Actually fix the dashboard showing every registered phone as "Offline" (the
0.2.6 read-until-Complete change addressed the wrong layer).

- **Root cause (diagnosed live):** `PJSIPShowEndpoints` parsing was fine —
  `/api/status` already returned `DeviceState: "Not in use"` for all 8 rooms.
  The failure was isolated to two places: (1) `registered` was derived *only*
  from a `PJSIPShowContacts` match that never landed because the AMI client
  keyed contacts on an `AOR` field that `ContactList` does not carry (its
  identity is `Endpoint`) and read `URI` where Asterisk sends `Uri`, so every
  contact keyed on `""`; and (2) the browser pill used
  `device_state.includes('use')`, which matches `"Not in use"` and painted idle
  phones orange.
- **Case-insensitive AMI parse:** `_ami_command` now lower-cases every response
  key, so no caller can be broken by Asterisk's inconsistent field casing again
  (applies to endpoints, contacts, and channels at once).
- **Registration from device state:** a PJSIP endpoint reads `Unavailable` with
  no reachable contact and `Not in use` once one binds — so `registered` is now
  taken from `DeviceState` (the signal Asterisk already aggregates), with
  contact reachability as a secondary confirm. The per-contact row is enrichment
  (status text + RTT) only. Contacts are keyed by `endpoint` (then `aor`) with an
  `objectname`-prefix fallback so a renamed field can't silently drop them.
- **Pill fix:** `"Not in use"` → green **Registered**; only an active call state
  (`In use`/`Ringing`/`Busy`/`On Hold`) → orange; otherwise red **Offline**.
- **Contacts keyed correctly:** the `ContactList` event has no `Aor` field — the
  endpoint identity is its `Endpoint` field — so RTT and real contact status now
  populate instead of silently dropping (an adversarial review caught that the
  prior keying only worked by `ObjectName` accident).
- **Auth failures are now visible:** a wrong/rotated AMI secret previously read
  as `ami_ok=true` with every phone "Offline" and no banner — indistinguishable
  from a real outage. A failed AMI login now surfaces the "cannot reach Asterisk
  Manager" banner.
- **Hardened stream read:** the list terminator is matched on a real
  `Event: …Complete` line (not a bare substring), so an attacker-influenced field
  value — an inbound trunk `CallerIDName` or a phone `UserAgent` containing
  "Complete" — can't truncate the live view; plus an upper bound on the buffer.
- **Testability:** the AMI client moved to a framework-free `webui/ami.py` and
  gained a plain-`python3` test suite (`tests/test_webui.py`) covering the
  casing, ContactList identity, DeviceState registration, terminator, and
  auth-failure paths — the regression net that was missing.

## 0.2.6

Fix the Ingress dashboard always showing rooms as "Offline".

- **AMI event truncation:** the web UI sent `Login → action → Logoff`
  back-to-back, but `PJSIPShowContacts`/`PJSIPShowEndpoints` stream their
  results as async events ending in a "...Complete" event. Sending `Logoff`
  immediately made Asterisk close the socket before the events finished, so the
  contact list arrived empty and every room read "Unregistered" even when fully
  registered. Now reads until the action's "...Complete" event, then logs off.

## 0.2.5

Engaged-line handling + end-of-call tone, from live testing.

- **Instant busy on an engaged line:** the operator now checks the room's
  `DEVICE_STATE` before dialing — if it's already on a call, it plays "That line
  is busy" immediately instead of dialing (which made the gateway *call-waiting-
  ring* the busy line, so the caller heard rings then a delayed message). No
  gateway change needed.
- **End-of-call tone:** every operator hangup path (and the end of a connected
  call, when the far end hangs up) now plays a short two-tone cue (`sw-endtone`)
  so a caller on an antique handset hears that the line is down.

## 0.2.4

Operator now tells the caller *why* a connection didn't complete.

- **Busy / no-answer / unavailable handling:** when the operator dialed a room
  that was busy, didn't answer, or wasn't registered, the dialplan fell through
  to a bland "Goodbye" — indistinguishable outcomes. Now it branches on
  `${DIALSTATUS}` and plays a spoken status: "That line is busy…",
  "There's no answer…", or "That room isn't available right now." (new prompts
  `sw-busy`, `sw-noanswer`, `sw-unavailable`).
- **Observability:** Asterisk now runs at `-vvv`, so the log shows dial outcomes
  (`Operator dial <ext> -> <DIALSTATUS>`) and full call tracing — call volume on
  a home PBX is low, so the extra verbosity is worth the diagnosability.

## 0.2.3

Tune the operator from the first real on-Pi calls (whisper.cpp recognized
"Kitchen", "Living Room", and a full sentence at 1.0 — these are polish fixes).

- **Clipped-word recognition (prefix match):** the narrowband line drops soft
  word tails, so whisper heard "Basement" as "Base." The matcher scored that an
  ambiguous tie (Basement vs incidental fuzzy overlap with Master Bedroom) and
  refused to connect. Added a word-prefix bonus so a heard word that's a clean
  prefix of a room name wins decisively ("Base"->Basement, "Din"->Dining).
- **Double "Goodbye":** on a no-match the AGI prompt already ended with
  "Goodbye" and the dialplan played another — dropped it from
  `sw-no-such-room` ("Sorry, I couldn't reach that room.") so there's one.
- **Log noise:** silence the `audioop` DeprecationWarning the STT wrapper
  emitted on every call.

## 0.2.2

Fix the voice operator never recording (no pause to speak, prompts running
together).

- **`RECORD FILE` aborted before recording:** the AGI passed an offset arg and
  `BEEP` to `RECORD FILE`. The minimal Alpine `asterisk-sounds` has no built-in
  `beep` file, and — worse — the offset positional makes `res_agi` treat it as a
  beep request and abort the record, so no audio file was ever written. The STT
  wrapper then ran on a nonexistent file and both retry prompts played
  back-to-back with no chance to speak. Fixed: record as
  `RECORD FILE … <timeout> s=<silence>` (no offset, no `BEEP`), and play a
  bundled `sw-beep` "speak now" cue instead of the absent system beep. Also
  bumped the record window to 7 s / 3 s trailing-silence for slower speakers.

## 0.2.1

Fix an Asterisk crash-loop introduced in 0.2.0.

- **astdb ownership (regression fix):** the operator added files under
  `rootfs/var/lib/asterisk/` (the AGI + prompt audio), and `COPY rootfs /` reset
  `/var/lib/asterisk` to root-owned. Asterisk runs as the `asterisk` user and
  could no longer create `astdb.sqlite3` there (`ASTdb initialization failed —
  ASTERISK EXITING`), crash-looping with 0 phones registered. The asterisk
  service's startup chown now covers `/var/lib/asterisk` alongside run/log.

## 0.2.0

Add a **voice operator** — dial `0`, say a room name, get connected.

- **Why:** rotary/pulse antique phones can't drive DTMF menus (no `*`/`#`), so
  voice is the natural interface. Dial `0`, the operator greets you, you say the
  room ("Kitchen", "the study"), and it connects the call.
- **Fully offline.** Speech recognition is **whisper.cpp**, built from source in
  the image (Vosk was evaluated first but ships only glibc wheels — no musl/apk —
  so it can't run on the Alpine base). No cloud, nothing leaves the house.
- **Architecture:** dial `0` → `[operator]` dialplan context → a stdlib Python
  **AGI** that plays prompts, records the caller, and shells out to
  `switchboard-stt` (the only component that touches whisper). The AGI sets
  channel vars; the **dialplan does the Dial, and only to a known room ext** —
  so a recognizer error can never dial an arbitrary endpoint. The recognizer is
  biased toward your room names and a fuzzy matcher resolves near-misses; a
  near-tie between two rooms re-prompts rather than guess.
- **New options:** `operator.enabled` (default true) and `operator_synonyms`
  (extra spoken names per room, e.g. "office"/"den" → the study).
- Prompts are pre-recorded audio (no runtime TTS dependency). Build is
  multi-stage so the C++ toolchain doesn't ship in the final image.

## 0.1.6

Fix an AMI regression from v0.1.4.

- **AMI privileges (regression fix):** v0.1.4 emptied the manager `write` classes
  on the assumption the Ingress UI was read-only. But Asterisk gates the UI's
  status actions (`PJSIPShowEndpoints`, `PJSIPShowContacts`, `CoreShowChannels`)
  on *write* authority, so every poll was denied (`RequestNotAllowed` in the
  log) and the dashboard could never show a phone as registered. Restore the
  minimum needed (`write = system,call,reporting`) while still excluding the
  dangerous `command` (CLI/RCE) and `originate` (place-calls) classes — keeping
  the least-privilege intent without breaking status.

## 0.1.5

Close the two deferred high-severity items from the v0.1.4 review.

- **Ingress access control (H1):** the web UI is host-network-exposed, so its
  port was reachable directly on the LAN, bypassing Home Assistant Ingress auth
  (the `/api/status` roster/call data leaked). Per the add-on docs, the app now
  rejects any client other than the Supervisor (`172.30.32.2`, plus loopback)
  with `403`. The bind is unchanged, so Ingress is unaffected.
- **Toll-fraud guard (H2):** the outbound trunk dialplan now denies
  international (`011`) and premium-rate (`900` / `1-900`) destinations before
  the general outbound rule. Normal dialing is unchanged. (Trunk is still off by
  default.)

## 0.1.4

Security & robustness hardening of the config generator and Ingress UI
(hardening only — no feature changes; for valid inputs the only generated-config
change is the AMI least-privilege tightening below).

- **Input validation / config-injection defense:** room names, secrets, and all
  trunk fields are now scrubbed of control characters before being written into
  `pjsip.conf` / `extensions.conf`; entries that can't be made safe are skipped
  with a log instead of corrupting the config. `dial_prefix` and
  `outbound_caller_id` are charset-validated.
- **Rooms validated once (`valid_rooms`)** and shared by both renderers: dedupes
  colliding extensions, enforces the 2–6 digit ext rule, and keeps `pjsip.conf`
  and the dialplan in sync. Warns when zero valid rooms remain.
- **No secrets in logs:** the skip log no longer prints the room dict (which
  contained the plaintext secret) — only the extension.
- **Least-privilege AMI:** the Ingress UI's manager account drops all write
  classes (was `system,call,command,reporting,originate`); it only ever reads.
- **Robust parsing:** a malformed `options.json` and non-numeric port/RTP values
  no longer crash the init oneshot (which would take the whole add-on down);
  they fall back to defaults (a malformed `options.json` is logged; non-numeric
  port/RTP values fall back silently).
- **Web UI XSS fix:** room labels and AMI caller-ID (attacker-controlled on
  inbound trunk calls) are HTML-escaped before rendering; AMI errors are
  reported to the browser as a generic message and logged server-side.
- **Dialplan correctness:** multi-character `dial_prefix` now strips the whole
  prefix (`${EXTEN:N}`) instead of a single character.

## 0.1.3

Log cleanup (cosmetic — the add-on already runs).

- Add a curated `modules.conf` that autoloads everything except the modules
  that only probe for hardware that isn't present in a container: `chan_alsa`
  and `chan_console` (the ALSA/JACK error spam), `chan_dahdi`, and a few
  deprecated ADSI / unused SQLite CDR-CEL backends. Cleaner logs, less memory.

## 0.1.2

Startup fix.

- Rework the AppArmor profile. The previous strict path allowlist blocked the
  s6-overlay init (`/bin/sh: can't open '/init': Permission denied`, crash
  loop). The profile now follows the documented HA add-on pattern: broad
  file/capability/signal/network access under a named, mediated profile, with
  explicit exec rules for the s6-overlay boot chain.

## 0.1.1

Build fix.

- Drop the non-existent `asterisk-pjsip` and `asterisk-sounds-en` Alpine
  packages that broke the image build. PJSIP ships inside the main `asterisk`
  package; `asterisk-sample-config` provides modules.conf so it autoloads.
- Music-on-hold sounds are now installed best-effort (like the Opus codec
  already was), so a missing optional package can never fail the build.
- Invalid-extension handling uses a generated congestion tone instead of a
  prompt sound file (no sounds package required for core calling).

## 0.1.0

Initial release.

- Asterisk 20 + PJSIP packaged as a Home Assistant add-on (Ingress + AppArmor).
- Room-to-room calling: each `rooms` entry becomes a PJSIP endpoint for one
  Grandstream GXW4216 V2 FXS port.
- Configurable codecs (`codecs` option). Default prefers G.711 µ-law for the
  analog path and also offers G.722 and **Opus** for HD-capable / IP endpoints.
  Opus codec module installed best-effort.
- Config generated from add-on options on every start (`switchboard-config`).
- Ingress web UI showing per-room registration and active calls (FastAPI + AMI).
- SIP trunk support (disabled by default): outbound via a dial prefix, inbound
  rings all rooms.
