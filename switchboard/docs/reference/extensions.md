# Extensions & feature codes

## Room extensions

An extension is **any 2–6 digit number you choose** except an all-zero one (`00`,
`000`, …), one per phone; they only need to be unique. Pick a scheme that leaves
room for the feature codes. The reference home wires its eight GXW FXS ports to
**`71`–`78`**, its WiFi cordless to **`79`** (this matches the `gateway_ports`
and `cordless_ext` defaults) and a softphone to **`80`**. A `10x` scheme (`101`,
`102`, …) works just as well for calling — the shipped placeholder rooms use it —
but then set `gateway_ports` and `cordless_ext` to your own extensions: otherwise
gateway health, wired link health and the cordless's registration check have
nothing to measure, and a WARNING about `gateway_ports` is logged at every start.

Whatever you pick, keep the single-digit `0` for the operator and (if you use a
trunk) a leading digit like `9` for the outside line, and don't collide with the
feature codes below.

**Pick numbers that nothing longer begins with.** The gateway and the cordless
send a number the moment it fully matches their dial plan, unless it is also
the start of a longer number they could still dial: then they hold it for their
no-key-entry timeout (4 s by default) or until `#`, and a rotary phone cannot
press `#`. With direct dial on, a room `12`–`19` is the start of `1` + an area
code; a code `41` beside directory assistance on `411` is the start of `411`.
The reference numbering has no such overlap, so `0`, every room and every
feature code sends on its last digit once the devices carry the matching dial
plan. At start the add-on logs a WARNING for each room or code that is the
start of another number it accepts, and logs the dial plan for its numbering on
the `device dial plan` line
([Dial plan & the send delay](gxw4216-gateway.md#74-dial-plan--the-send-delay)).

## Feature codes

Dial these from any room phone. Every feature except the operator has a `*_ext`
option to move its code and a `*_enabled` option to switch it off; the operator
on `0` has only `operator.enabled`. The defaults are:

| Dial | Feature | Section |
|-----:|---------|---------|
| `0`   | **Operator** — say a room, an extension, or any feature ("lights", "wake me up", "what time is it", "weather", "directory", "announce", "page") | [Operator](voice-operator.md#operator--dial-0) |
| `31`  | **Talking clock** | [Talking clock](wake-ups-and-clock.md#talking-clock--dial-31) |
| `32`  | **Wake-up call** — set or cancel by speaking the time | [Wake-up calls](wake-ups-and-clock.md#wake-up-calls--dial-32) |
| `33`  | **Home-automation voice menu** — control your lights | [Home-automation voice menu](voice-operator.md#home-automation-voice-menu--dial-33-or-say-lights-to-the-operator) |
| `34`  | **Page all** — house-wide intercom | [Page all](paging-and-announcements.md#page-all--dial-34) |
| `35`  | **Dial-a-status** — hear live Home Assistant readings | [Dial-a-status](voice-operator.md#dial-a-status--dial-35) |
| `36`  | **Announce** — speak a message out your Home Assistant speakers | [Announcements](paging-and-announcements.md#announcements--dial-36-phone--home-assistant-speakers) |
| `37`  | **Local voice assistant** — ask Home Assistant anything (*off by default*) | [Local voice assistant](voice-operator.md#local-voice-assistant--dial-37) |
| `411` | **Directory assistance** | [Directory assistance](voice-operator.md#directory-assistance--dial-411) |

`911` and `933` always answer with the emergency notice, and so do the dial
prefix followed by either when the trunk is on in prefix mode (`9911`, `9933`
with the default prefix). Since v0.124.0 a feature code set to one of those
numbers is skipped at start with a log line saying it is an emergency number;
before, it was emitted ahead of the notice and took its calls. A room numbered
that way is kept, with a warning at start: its phone registers and places calls,
and the operator, directory assistance, transfers, paging and inbound calls
reach it, but dialling its number plays the notice, so renumber it.

A feature's dial code is skipped (with a log line) if it collides with a room
extension or another code, but the underlying feature usually still works via
the operator, the scheduler, or the dashboard. Two exceptions: the talking
clock is fully disabled on a collision, and a collided page code stays
reachable only from the dashboard/console (the operator's "page" route is
dropped with it). The local voice assistant is also fully disabled on a
collision: nothing else routes into it, so a context with no dial code would be
unreachable dialplan that still reads as a working feature.

## In-call transfer (analog phones)

On a live call, an analog phone can blind-transfer with **`##`** and
attended-transfer with **`*2`**, except on an incoming outside call that rang it
straight from the line: the inbound trunk `Dial` arms no transfer codes.
Transfers are confined to internal destinations — you cannot transfer a call
out to the trunk. IP phones (like the cordless) use their own Transfer button.
A `*2` consult call to the operator counts as an outside line for the house
features and the message-waiting clear (see
[the operator](voice-operator.md#operator--dial-0)): to use those, dial `0`
directly.

---
