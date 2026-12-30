# The voice operator & directory assistance

All voice features share the same rotary-safe shape: a prompt plays, you speak one
short phrase after the beep, recognition runs **on-box** (whisper.cpp), and the
system acts. No keypress is ever required. A name that matches nothing (best score
below 0.6), or matches two rooms or lights almost equally (within 0.08), is asked
for again rather than guessed. A weaker match that clears 0.6 is acted on: the
operator connects it after "Connecting you now." without naming the room, 411
names the room and extension first, and the lights menu names the light (and its
state, when known) before asking for an action. At that step any reply with the
word "on" or "off" in it acts unless it also holds a cancel word, as does a one-
or two-word near-miss such as "of" or "one". The voice assistant (`37`) sends
whatever it heard, unless the whole reply is a goodbye, to Home Assistant's
built-in agent, which carries out any command it recognises without
confirmation. A wake-up is stored as soon as a time is parsed, then read back.
Speech never leaves the box.

**How the replies are spoken.** What a feature says that has no recording is
synthesized on the box by espeak-ng (`switchboard-tts`): the directory's
listings and its "connecting you" line, the lights menu's rooms, lights and
states, every dial-a-status line and reading, the announce line's prompts and
its read-back, the wake-up weather and calendar, and the voice assistant's
questions and answers. Since v0.122.0 that speech is mastered exactly as a
handset announcement is ("Shaped for the phone band" under [Announce onto a
handset](paging-and-announcements.md#announce-onto-a-handset--post-apiannounceext-home-assistant--phone)), by
the same code: one ffmpeg process filters it to the band with the consonants
lifted and resamples it to 8 kHz, then its speech level is set to the built-in
prompts' -15 dBFS and its peaks are held at -1 dBFS. espeak-ng's own output
measures -18.6 dBFS, so the replies are about 3.5 dB louder than before, level
with the prompts around them. Measured on a Home Assistant host, a 2-second
reply renders in about 0.20 s instead of 0.06 s, and a 9-second one in 0.28 s
instead of 0.08 s.

If ffmpeg is missing, exits with an error, runs past 3 seconds or returns
something that is not audio of the expected length, the reply is spoken exactly
as before v0.122.0. The limit is 3 seconds, not the announcements' 10, because
a reply's whole synthesis must finish within 20 seconds (25 for the assistant)
and espeak-ng alone may take 15; after a run past it, the shaping is skipped for
10 minutes, so a stalled ffmpeg delays one reply rather than every reply after
it. The Log tab gets one line per add-on start naming the cause, never the
words, for example
`[switchboard-tts] phone-band mastering failed (ffmpeg not found), so a reply was
spoken unmastered; later fallbacks are not logged`. `switchboard-tts` writes its
lines to the Log tab itself, so a caller hanging up while a reply is being made
does not lose one. Silence, a reply
shorter than 20 ms, and speech of 120 seconds or more are spoken unshaped and
not logged.

## Operator — dial `0`

Say what you want:

- **A room name** ("Kitchen", "the study") or a **spoken extension** ("seven four",
  "seventy-four") — you're connected to that room. Add aliases with
  `operator_synonyms`.
- **"Wake me up"** — jumps to the wake-up flow ([Wake-up calls](wake-ups-and-clock.md#wake-up-calls--dial-32)).
- **"Lights"** / **"automation"** — jumps to the home-automation menu (below).
- **"What time is it"** — jumps to the talking clock ([Talking clock](wake-ups-and-clock.md#talking-clock--dial-31)).
- **"Weather"** / **"power"** / **"battery"** / **"house status"** — jumps to
  dial-a-status (below), which answers that topic straight away. **"Status"** on
  its own opens its menu, and so does a request that names two topics, could mean
  either ("what's the temperature"), or has words in it that are not understood.
- **"Directory"** / **"who's here"** / **"list the rooms"** — jumps to directory
  assistance (below).
- **"Announce"** / **"over the speakers"** — jumps to announce ([Announcements](paging-and-announcements.md#announcements--dial-36-phone--home-assistant-speakers)).
- **"Page everyone"** / **"intercom"** / **"all call"** — jumps to page-all ([Page all](paging-and-announcements.md#page-all--dial-34)).

A **confident** room match wins over a feature word — an exact name, a configured
synonym, a full-word hit, or a recognizer-clipped prefix (all score ≥ 0.9, with the
exception below) — so a
handset named "Office", "Garage", even "Weather", still connects normally. A
weaker, merely-fuzzy room match does *not* win: the feature word takes it. That
ordering exists because neither pure precedence is right — a spoken "page" scores
0.60 against a room named "Garage", exactly the 0.6 room threshold, which it
clears, so room-first would send the caller to the Garage phone instead of the
intercom.

Since v0.131.1 part of a name is not enough beside a feature word. Any word of a
request can be the start of a room's name, or begin with one, so "Is the power
**off**?" rang the **Off**ice, "Is the power **back** on?" the **Back**yard, and "What
**time** is it?" a handset called **Tim**. When a request holds a feature word, a room
now wins only when

- its whole name was heard ("Is the power off in the office?", or "in the back yard?"
  for a Backyard);
- the name, cut short or not, is all that was said ("Solar." where there is a
  Solarium); or
- the request is to page and any part of the name was heard ("Page the kitch.",
  "Page, uh, Will." for William, "The kitch on the intercom.").

The words for every phone are no part of a name in a request to page: "Page the
house." with a Pool House, or "Page everyone." with an Eve, is every phone. "Page the
house" and "page everyone" stay so whatever else is said, unless a room's whole name is.

A request with no feature word is matched as before: "Off." rings the Office.

Two rooms that match almost equally well are asked again rather than guessed at. Since
v0.131.1 one such tie is settled: a name said as one that holds the other's name, such
as "the outdoor kitchen" where there is a Kitchen too ("I'm home. Get me the office." is
no Home Office). A request to page that fits two rooms ("Page the back." with a Back
Porch and a Backyard) is asked again as well; before, it rang every phone.

The two exceptions sit *ahead* of room matching entirely: "wake me up" and
"lights"/"automation" are tested first, so a room you literally name "Lights"
would be shadowed by the automation flow.

A spoken extension wins over a feature word too. Since v0.130.1 a number said
right before a unit, such as "seventy-two degrees", "75 percent" or "eleven
o'clock", is not taken as an extension, here or at 411.

A feature you name but have disabled falls through to a polite goodbye. If it
can't understand you after two tries, it says so and hangs up. Room-name matching
is deliberately forgiving of narrowband tail-clipping ("Base" → "Basement"), and
refuses to guess between two similar names. Since v0.130.1 a pause inside a
number ("seventy... four") or an "oh" before it ("oh, seven four") does not
matter, with two exceptions. A pause after a number that is itself an extension
ends it: "eighty... one" connects `80` where that is a room. And a number with a
pause in it gives way to a feature word here, and to a cancel or list word at 411.

Dialing `0` also **clears the caller's own message-waiting indicator** — the
stutter tone means "call the operator", and they just did. It is cleared after
the call is answered and in the background, so it never delays the greeting. It
applies only to a call from a configured room's own phone, identified by the PJSIP
endpoint configuration assigns, never by caller ID, which a caller can set. So an
outside caller transferred to `0` is skipped, and so is a `*2` consult to `0`
(dial `0` directly instead). It also applies only while `mwi_enabled` is on.

**House features are for the room phones** (since 0.110.0). Lights, dial-a-status,
announce and page act on the house, so the operator hands them only to a room
phone that dialled `0` itself. An outside caller transferred to the operator, or a
room's `*2` consult to `0`, can still be connected to a room, use the directory or
hear the clock. A wake-up request reaches the wake-up flow but sets nothing,
because that flow identifies the room from the calling phone's own channel, so
they hear "No wake-up call was set". Asked for anything else, they hear the
operator's goodbye. The same check runs again when each of those features
starts, including when it is dialled by its own code.

## Directory assistance — dial `411`

Say a room name to be connected, or say **"list"** to hear every room and its
extension read out. Resolution is ordered so a mishearing degrades safely:

1. an **unambiguous** room match (score ≥ 0.9 — exact name, synonym, spoken
   extension, or a recognizer-clipped prefix) connects outright, so a room
   genuinely called "List" or "Cancel" is still reachable by name;
2. otherwise a cancel word ("goodbye", "never mind", "stop") ends the call;
3. otherwise a fuzzy "list" reads the directory — the narrowband line turns
   *list* into *lift* / *least* / *last*, and those used to clear the room
   threshold and dial a bedroom;
4. otherwise a **weaker but above-threshold** room match connects.

So it does connect on a less-than-confident match — step 4 is the point of the
service. What it will not do is connect on a name the matcher rejected outright
or found ambiguous between two similar rooms; those re-prompt. It speaks the room
name and extension before connecting, which is your cue to hang up if it guessed
wrong. If the add-on's voice fails at that moment, you hear "Goodbye." and are
connected anyway. Saying "list" doesn't burn a retry (capped at three
read-outs); three unresolved replies end the call.

## Home-automation voice menu — dial `33` (or say "lights" to the operator)

A guided flow: it asks for a room, then a light in that room, tells you whether
it's on or off, and asks you to say "turn on", "turn off", or "cancel". It reads
your lights and areas live from Home Assistant. Say "list" at any step to hear the
options. Lights with no assigned area appear under "Unassigned"; say
"Unassigned" to choose them (since v0.125.0: before, saying it ended the call).
If Home Assistant has an area actually named "Unassigned", they join it, except
one named like a light already in that area.

Saying a room's or a light's whole name chooses it even when the name holds or
sounds like a command word, such as "Top Floor" (close to "stop"), "Exit Sign"
or "All Lights" (since v0.125.0: before, such names could not be chosen). A
command word on its own still cancels or lists, unless a room or light is named
exactly that word. Two lights with the same name in one room cannot be told
apart; give them different names in Home Assistant. "Cancel" at any step ends
the call with "okay, goodbye"; two replies at one step that it cannot match
(asking for the list does not count) end it with "sorry, I didn't get that".

## Dial-a-status — dial `35`

A looping voice menu that speaks live Home Assistant readings on demand. Say:

- **"power"** (or battery / solar / grid) — your power/battery status.
- **"weather"** — a short local forecast (from the U.S. National Weather Service,
  using your Home Assistant location).
- **"house"** — thermostats and a light count.

A topic already named to the operator ("weather") is answered first, without the
menu (since 0.131.0); dialling `35` always opens with the menu.

It re-asks "anything else?" after each answer, but the loop is bounded: it stops
after **8 answers**, and it gives up (with "okay, goodbye") as soon as **two
replies in a row** go unrecognized at the same prompt. Say "goodbye" to leave
early. The cap is a backstop against a noisy or wedged line holding a channel
open indefinitely.

## Local voice assistant — dial `37`

**Off by default.** Set `assistant_enabled: true` to switch it on.

Dial `37`, say a command or a question in plain language, and hear the answer.
Unlike the [home-automation menu](#home-automation-voice-menu--dial-33-or-say-lights-to-the-operator) (dial `33`) there is no guided room →
light → action script: you say the whole thing at once, and anything Home
Assistant's own voice assistant understands works here too.

It re-asks "anything else?" after each answer. The loop is bounded: it stops
after **5 recordings**, and it gives up as soon as **two turns in a row** are
silent or unintelligible. Say "goodbye", "cancel", "never mind", "that's all"
or "thanks" to leave early — and, since v0.82.0, simply **"no"** works too, along
with "nope", "nah", "no thanks" and "that's it". That is the natural answer to
"anything else?", and until then it was sent to Home Assistant, matched nothing,
and came back "Sorry, I couldn't understand that". A decline only ends the call
when it is the *whole* utterance, so "no, turn on the kitchen light" is still a
command. The same whole-utterance rule applies to the other endings, so
"turn off the porch light" and "stop the music" are treated as commands, not
as hang-ups.

**Nothing on this path leaves the machine.** The recording is transcribed by
this add-on's own speech recognition, the text goes to Home Assistant's
built-in `conversation.home_assistant` agent, and the reply is spoken by this
add-on's own voice. No cloud speech-to-text, no cloud text-to-speech, no cloud
conversation agent — an internet outage does not affect it. (Home Assistant
Cloud's assistant is *not* used even if you have a subscription.)

**Where it leaves — and does not leave — a record.** "Nothing leaves the
machine" is a statement about the network. It is not, on its own, a statement
about what stays behind, so here is that separately.

Each turn writes one row to `/data/state/assistant.jsonl` inside the add-on:
what was heard, what was replied, how long recognition, Home Assistant and the
voice took, and — when a turn produced nothing — which of the several possible
reasons applied. Some calls also add a row that is not a turn (`ha-unavailable`,
`bias-failed`, `ended-unheard`, `ended-max-turns`, `tts-failed` or `fatal`). It
holds the last 400 rows and then discards the oldest.

That file is inside the add-on's private data, not the shared folder. It cannot
be read from a file browser, a Samba share, or another add-on; the container
shell is closed while protection mode is on, and add-on backups are encrypted.
It is also never copied to `/share`, which the rest of this add-on uses
precisely *because* that directory is readable from outside — the call-quality
and delivery ledgers live there for that reason, and this one deliberately does
not. Nothing spoken is written to either `asterisk.log`.

Each reply is spoken from a WAV the add-on renders in its container's `/tmp`
and deletes once it has played. A call that hangs up while its reply is being
rendered or played skips that deletion. Since v0.123.0 the web UI's
once-a-minute housekeeping removes such a file 10 to 11 minutes after it was
written; before that it stayed until the add-on restarted. Like the turn
file, it is out of reach of a file browser, a Samba share or another add-on.

The add-on's log is a different matter. Each voice feature's recognizer writes a
line there for everything it hears, and the assistant adds one per turn. A reply
that dial-a-status, the directory, the announce or the wake-up readout could not
render adds one too, and the announce's confirmation repeats what the caller
said; since v0.126.0 that line follows the same switch. (The wake-up readout's
separate note that it skipped the weather or a calendar entry still names what
it skipped.) That log is readable by Home Assistant administrators through the Supervisor, and it is
kept for a few days, across a restart of the host. With
`assistant_transcripts` on, those lines quote the words; with it off, they give
only the outcome and the length.

Set `assistant_transcripts: false` to keep the diagnostics without the words.
Every timing, outcome and failure reason is still recorded, in the file and in
the add-on's log; only what was said is withheld, replaced by its length. The switch is meant to cost privacy, not
visibility — a setting that also made the feature undebuggable would just be
left on.

To read it you need host-level access to the container — which is exactly the
access the paragraph above says an ordinary reader does not have, and both
statements are meant to be true at once. The file is out of reach of a file
browser, a Samba share or another add-on; it is not out of reach of whoever
administers the machine. With the add-on's protection mode turned off and a
shell on the host:

```
sudo docker exec app_<slug> tail -n 20 /data/state/assistant.jsonl
```

`<slug>` is the add-on's ID, the name of its config folder; an older Supervisor
names the container `addon_<slug>`.

A turn that worked looks like this (wrapped for print):

```json
{"v":1,"ts":1788700000,"outcome":"answered","chan":"PJSIP/79-0000000c",
 "call":"1788700000.42","ext":"79","turn":1,
 "heard":"turn on the kitchen lights","reply":"Turned on 2 lights",
 "response_type":"action_done","stt_ms":1840,"converse_ms":410,"tts_ms":900,
 "turn_ms":9200,"rec_ms":4300,"rec_end":"timeout","wav_bytes":68844}
```

`outcome` is the field to read first:

| `outcome` | What happened |
| --- | --- |
| `answered` | A command was heard, sent to Home Assistant, and the reply spoken. With `tts_fallback: true` the voice failed, and a stock prompt played in place of the reply. |
| `bias-failed` | The recogniser's hint list could not be built. The call continued with a smaller one. |
| `ended-max-turns` | Five recordings were used without a goodbye. |
| `ended-unheard` | Two turns in a row produced nothing, so it gave up. |
| `fatal` | The assistant crashed. `detail` carries the exception. |
| `goodbye` | The caller ended it themselves. |
| `ha-unavailable` | Home Assistant could not be reached, or did not answer the opening check within 5 seconds; the call was apologised out. |
| `no-speech` | The turn produced no text. `reason` says which: `silence` (the recogniser returned no words), `timeout`, `spawn-error` or `error`. `silence` usually means nothing was said, but a speech server that accepted the recording and then failed is logged the same way; its `stt_err` then holds `whisper-server post-connect failure` or `whisper-server HTTP <status>`, neither of which ordinary silence writes. |
| `tts-failed` | The voice failed twice on one call, so it apologised and hung up rather than continuing in silence. `tts_fails` carries the count. One failure is tolerated: a long answer can outrun the synthesiser's time limit while it is perfectly healthy, so one is a slow sentence and two is a broken voice. |

`no_reply: true` marks a turn sent to Home Assistant that got no answer within
15 seconds (since 0.130.5): the command may still have been carried out. A turn
on which Home Assistant could not be reached has no `no_reply`; neither has a
`response_type`.

`rec_end` says how the recording finished. It reads `timeout` on practically
every row: the caller stopped talking, or the 8-second recording limit was
reached, and `rec_ms` tells those two apart. A caller who hangs up while
recording normally leaves no row for that turn, because Asterisk ends the script
at hangup. A key press does not end the recording.

`chan` is the channel name, which the call-quality ledger ([Per-call quality](health-monitoring.md#per-call-quality-call_quality_alerts)) also
records, so a row here lines up with the matching row there for the same call —
"it gave a wrong answer" and "the audio was bad" become one question rather
than two. Match on `chan` and a nearby `ts`, since channel names repeat after an
Asterisk restart. `call` is Asterisk's unique id for the leg; the call-quality
ledger does not carry it.

**Who can reach it.** Anyone who can pick up a house phone: family, guests, a
child, a visitor left alone in a room with an extension. **Not** an outside
caller. Three independent mechanisms stop that: the `[assistant]` context
answers only a configured room's own phone, identified by its PJSIP endpoint
(since 0.110.0); the inbound trunk `Dial` arms no `t`/`T` (its options are `r`
and a `b(...)` pre-dial handler that tags the ring of an outside call), so no
in-call DTMF transfer is ever armed for the outside party; and even if one were,
transfers are confined by `__TRANSFER_CONTEXT` to `[internal-xfer]`, which
contains only room extensions and `0` — no feature codes at all. See [Toll-fraud protection](sip-trunk.md#toll-fraud-protection).

**What it can act on.** Only entities exposed to Assist
(*Settings → Voice assistants → Expose*). Exposing an entity makes it reachable
from **every phone in the house**, so treat that list as the real security
boundary. Two things worth knowing about it:

- A **garage door, lock, or anything that opens or unlocks should not be
  exposed.** A voice command is not authenticated — the phone in the guest room
  is as good as the one in the kitchen.
- Entities that **silence an alarm or disable a safety automation** deserve the
  same treatment even though they actuate nothing: a switch that turns off
  critical power alerts is a security control, and turning it off by voice
  leaves no visible trace.

**Duplicate names break commands.** The intent matcher resolves by spoken name,
so two exposed entities sharing a name make both unreliable. This bites in a
non-obvious way: Home Assistant's `switch_as_x` helper creates a `light.*`
wrapper *from* a `switch.*`, giving one physical device two entity IDs with the
identical friendly name. Expose the `light.*` (it answers brightness intents
too), not the switch.

**Phrasings that work.** The built-in agent is a fixed-sentence matcher, not a
language model, so the wording matters:

| Goal | Say |
|---|---|
| A binary sensor | "is the front door motion on" (not "is there motion at the front door") |
| Check something | "is the master bath fan on" |
| Control a light | "turn on the kitchen lights" |
| Read a sensor | "what is the camera health" |
| Survey | "what lights are on" |
| Temperature | "what is the temperature in the hallway" |

**Temperature needs a room.** A bare "what is the temperature" fails when more
than one thermostat is exposed. A smart speaker resolves this from the room it
sits in; a phone call carries no room, so name the area. This also means your
thermostats must have an **area** assigned — without one, even the room-qualified
question fails.

**Say the whole command in one go.** Each utterance is a fresh request, and that
is a property of Home Assistant's built-in agent rather than a shortcut taken
here: it is a sentence matcher, not a dialogue manager. Measured on this system,
`continue_conversation` comes back false for every ambiguous phrasing, and a
second turn sent with the previous turn's conversation id is matched as a new
independent sentence. It never asks "which light?" — an ambiguous command simply
fails, so name the room or the device the first time.

---
