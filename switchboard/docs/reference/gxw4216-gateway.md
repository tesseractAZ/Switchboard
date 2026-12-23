# Grandstream GXW4216 V2 provisioning

Each FXS port becomes one SIP **user** that registers to this add-on. The GXW is
configured through its own web UI (this add-on does not push config to it).

## 7.1 Point the gateway at Home Assistant

**Profiles → Profile 1 → General Settings**

- **SIP Server**: the LAN IP of your Home Assistant host. (The add-on uses host
  networking, so Asterisk listens there on UDP 5060.)
- **SIP Transport**: UDP
- **NAT Traversal**: No (everything is on the LAN)

**Profiles → Profile 1 → Audio Settings**

- **Preferred Vocoder**: **PCMU (G.711 µ-law)**. Switchboard only offers µ-law, so
  PCMU must be in the gateway's list; anything else it advertises is simply never
  selected ([Codecs](codecs.md)).
- **Disable** silence suppression / VAD for the cleanest analog audio and to keep
  antique sets' tones intact.

## 7.2 Configure each FXS port

For each wired port, under **FXS Ports**:

| Field | Value |
|-------|-------|
| **SIP User ID** | the extension, e.g. `72` |
| **Authenticate ID** | the same extension |
| **Authenticate Password** | the room's `secret` from the add-on options |
| **Name** | the room label, e.g. `Kitchen` |
| **Profile ID** | Profile 1 |
| **Enable Port** | Yes |

Save & **Apply**; reboot the gateway if ports don't register.

> **Message-waiting stutter tone (optional).** For the message-waiting indicator
> (dashboard **Message** button / **Msg** badge, console `M` / ✉) to produce the
> classic **stutter dial tone** on an antique handset, enable **"Send Stutter
> Dialtone for MWI"** / **"MWI → Stutter Tone"** in Profile 1 (or per port); the
> label varies by firmware. Without it the indicator still tracks in the
> dashboard, but the dial tone won't stutter.

## 7.3 P-codes and the SSH shell

The GXW's **SSH command shell** reads and writes settings by P-code. It takes
the **bare number**: `get 4200` reads the dial plan, while `get P4200` prints
`(null)` whatever the value is.

The shell is not proof of what is in effect. A `set` + `commit` from the shell
has been seen not to reach the settings the gateway runs with: a dial plan and
`P85` written that way were found not in effect months later, the gateway still
running Grandstream's factory plan, so a shell `get` may show a value the
gateway does not use. Where the shell and Grandstream's `export`/HTTP config
views disagree (the views show the firmware default for many Profile-1 codes),
do not assume the shell is right. Make changes in the web UI (or through the
device's HTTP API), read them back there after a reboot, and check the
behaviour itself: a room that rings the moment its last digit is dialled shows
the dial plan is in effect.

```
ssh admin@<gateway-ip>        # password = the GXW admin password
> config                      # enter config mode
CONFIG> get 4200              # read a value (no "P")
CONFIG> exit
```

Useful P-codes (Profile 1 is shared by every FXS port assigned to it in [§7.2](#72-configure-each-fxs-port); type
them at the shell without the `P`):

| P-code | Setting | Reference value |
|--------|---------|-----------------|
| `P32` | Register Expiration (minutes) | `2` (fast re-register after a restart) |
| `P37` | **Voice Frames per TX** (G.711 ptime = value × 10 ms) | `2` (20 ms) |
| `P57` | Codec preference | µ-law first |
| `P72` | Use `#` as dial key | `1` (enabled) |
| `P81` | **Unregister On Reboot** (Profile 1) | `1` — a gateway restart then leaves `Removed contact … due to request` (on some or all ports) in `/data/state/asterisk.log` (and in the Log tab at `info`, `debug` or `trace`); see [Troubleshooting](troubleshooting.md) |
| `P85` | **No Key Entry Timeout** (global; seconds the gateway waits after the last digit before sending) | `4` (the factory value) — see [§7.4](#74-dial-plan--the-send-delay) |
| `P4200`–`P4203` | **Dial Plan** (per profile; the FXS ports use Profile 1 = `P4200`) | see [§7.4](#74-dial-plan--the-send-delay) |
| `P21929` | **Automatic Reboot** (global; `0` off, `1` daily, `2` weekly, `3` monthly) | `2` (weekly). Optional: every wired phone drops for about a minute at each scheduled reboot, which leaves a "phones dropped" card in Home Assistant's notifications and no phone push; see [Troubleshooting](troubleshooting.md) |
| `P21930` | Automatic Reboot hour | `1` (01:00) |
| `P21931` | Automatic Reboot day of the week (weekly schedule) | `1` (Monday) |
| `P28118` | Automatic Reboot day of the month (monthly schedule) | not used with a weekly schedule |

## 7.4 Dial plan & the send delay

The gateway, not Asterisk, decides when a number is complete. It sends the
digits the moment they fully match a dial-plan entry that no other entry could
still extend. A number that is also the start of a longer one waits for the
**No Key Entry Timeout** (`P85`), or until `#` is pressed (`P72`); a rotary
phone cannot press `#`.

**Grandstream's factory plan, `{ x+ | \+x+ | *x+ | *xx*x+ }`, makes every number
wait**: `x+` (one or more digits) can always take another digit, so every room
and code sits out the full timeout. Replace it.

At start the add-on logs the plan for its configured numbering on the
`device dial plan` line and writes it to `/run/switchboard/device-dialplan.txt`.
The plan lists exactly what the add-on answers: `0` (while the operator is on),
every room, every feature code it emitted, `911` and `933`, and with the trunk
on the outside-number entries. A WARNING follows for every number in it that
would still wait because a longer entry begins with the same digits, such as a
room `12`–`19` with direct dial on (the start of `1` + an area code) or a code
`41` beside directory assistance on `411`, and for a plan longer than the 1,024
characters the cordless's dial plan setting holds.

The reference home (rooms `71`–`80`, feature codes `31`–`37`, the trunk on with
`direct_dial: true`) uses:

```
{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933 | 1[2-9]xx[2-9]xxxxxx | [256]xxxxxxxxx | \+x+ | *x+ | *xx*x+ }
```

- `0`, the rooms `7[1-9]` and `80`, the codes `3[1-7]`, and `411`, `911` and
  `933` are each the start of no other entry, so each sends on its last digit:
  `0` on the first, the rooms and codes on the second, the three-digit numbers
  on the third. `911`/`933` are always emitted by the add-on and must be
  dialable from the gateway, or the spoken emergency notice cannot be reached
  at all.
- `1[2-9]xx[2-9]xxxxxx` is `1` + a 10-digit number, the shape Asterisk routes in
  direct mode (`_1NXXNXXXXXX`); it sends on the eleventh digit.
- `[256]xxxxxxxxx` lets a 10-digit number dialled **without** the `1` still
  reach Asterisk, which answers it with a prompt saying it needs a `1` in front.
  It lists only the first digits from `2` to `9` that begin no other entry
  (none of the rooms, codes, `0`, `1`, `4` or `9` begins with them), so it
  delays nothing. A 10-digit number without the `1` that begins with any other
  digit does not reach that prompt: if its first two or three digits are a
  room, a code or an emergency number (`72…`, `33…`, `911…`), the gateway
  sends those at once and the call goes there; otherwise the number matches
  no entry of the plan.
- `\+x+`, `*x+` and `*xx*x+` keep `+` numbers and star codes dialable from the
  factory plan; they wait for the timeout or `#`.
- **`P85 = 4` seconds**, the factory value, is the reference. With this plan
  nothing waits for it except star codes, `+` numbers and misdials; it also
  ends a number wherever the caller pauses between two digits for longer than
  the timeout. A slow **rotary/pulse** dial of a long number can leave such a
  pause, so the longer value is the safer one. It's a single global value (no
  per-port setting).

Set the plan in the web UI, **Profiles → Profile 1 → Dial Plan** (`P4200`), or
through the device's HTTP API, keep **Use # as Dial Key** on, and read the plan
back in the web UI after a reboot (see [§7.3](#73-p-codes-and-the-ssh-shell)
for why the SSH shell is not enough). The WP826 cordless takes the same plan on
its Account 1 ([Dial plan](wp826-cordless.md#dial-plan)).

For **pulse/rotary** phones, enable the **Pulse Dialing** option on that FXS port.

**Prefix mode** (`direct_dial: false`): Asterisk accepts anything after the
prefix (`_9.` with the default `9`), so no entry can tell where an outside
number ends. For the reference numbering with the default prefix the plan is
`{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933 | 9911 | 9933 | 9x+ | \+x+ | *x+ | *xx*x+ }`:
rooms, codes and `0` still send on their last digit, as long as none begins
with the prefix digit, while an outside number, the prefixed `9911`/`9933`,
and `911` and `933` themselves (which also begin `9x+`) wait for the timeout
or `#`; the start log warns about each of the four. With the trunk off the plan
has no outside-number entries and no `[256]` helper. The start-log line gives
the plan for your own prefix and numbering.

## 7.5 Verify

On the **Switchboard** panel, each provisioned room shows **Registered** within
~30 s. If not, see [Troubleshooting](troubleshooting.md).

---
