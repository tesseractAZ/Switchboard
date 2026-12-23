# Adding an outside line (SIP trunk)

1. Sign up with a SIP-trunk provider (host, username, password, a DID).
2. In **Configuration**, set:
   ```yaml
   trunk:
     enabled: true
     provider_host: sip.example.com
     port: 5060
     username: "100000_sub"
     secret: "provider-password"
     from_domain: sip.example.com
     outbound_caller_id: "12135550123"
     inbound_ext: "79"        # ring one room, or "79,80", or "" for the whole house
     dial_prefix: "9"         # or set direct_dial: true to drop the prefix (below)
     registns: true
   ```
3. **Restart** the add-on.
4. **Outbound**: dial `9` then the number. Prefer dialing **without** a prefix?
   Set `direct_dial: true` — then you dial **`1` + the 10-digit number** (like a
   cell), while your room extensions (2–6 digits) and feature codes still ring
   internally.
   The leading `1` is required (a bare 10-digit number won't dial out); that's what
   keeps a room or feature code that does not begin with `1` from being the start
   of an outside number. `011` international and `1-900` premium stay blocked,
   and **911 is not routed** (no E911 — use a cell for emergencies). Don't try to
   disable the prefix by blanking `dial_prefix`; the options form reverts a
   cleared field to its default, so use the `direct_dial` toggle. An extension
   `12`–`19` does begin like `1` + an area code, so the gateway and cordless hold
   it for their no-key-entry timeout (or `#`), and the add-on logs a WARNING for
   it at start. The devices' own dial plans decide when a number is sent; set
   them to the plan the add-on logs at start
   ([Dial plan & the send delay](gxw4216-gateway.md#74-dial-plan--the-send-delay)).
5. **Inbound**: rings the `inbound_ext` room(s), or every room if blank. Outside
   calls ring with a **distinctive ring** on the WP826 cordless (an
   `Alert-Info: …;info=outsideline` tag; analog handsets ignore it).

With `enabled: false`, none of the trunk config is emitted and the PBX is purely
room-to-room.

## Toll-fraud protection

The trunk is where the internet meets your phone bill, so several defenses are
layered on automatically (details in [SECURITY.md](../../SECURITY.md#toll-fraud-the-trunk-threat-model)):

- **Blocked prefixes** — international (`011`) and premium (`900`, `1-900`) are
  rejected before any outbound rule.
- **Inbound calls arrive with no in-call feature codes**, and an outside caller
  can never key `##` into an outbound path: every transfer resolves in a context
  with rooms and the operator only.
- **Transfers are internal-only** — a transferred outside caller lands in a context
  with no outbound rule at all.
- **Provider-initiated transfers (REFER) are rejected.**
- The trunk **re-registers every 120 s** to hold the router's NAT pinhole open
  (many providers, e.g. VoIP.ms, don't answer keep-alive OPTIONS reliably, so the
  AOR is deliberately not qualified).

## Emergency calls are not carried

**This PBX cannot reach 911.** The trunk provider has no service address
registered for it, so an emergency call could not be routed to the correct
dispatcher even if it completed. Dial `911` from any house phone and Switchboard
answers immediately with a spoken notice telling the caller to hang up and use a
mobile — in **both** dial modes, and before any trunk pattern can match.

That explicit handling matters: in prefix mode the outbound pattern `_9.` also
matches `911`, and before v0.49.0 it would strip the prefix and dial the
remainder (`11`) out to the PSTN — a wrong call placed during an emergency.
Anyone relying on these phones should be told to keep a mobile for
emergencies.

## Registration resilience

The REGISTER refresh is the trunk's lifeline (§ NAT note above) — and losing it
used to be permanent: Asterisk's default `max_retries=10` means a WAN outage
longer than ~10 minutes made Asterisk **stop trying** for good, and nothing ever
restarted it. That exact failure occurred live: a 75-minute
WAN blip silently killed inbound calling for 24 hours (outbound was unaffected —
it authenticates per-INVITE). v0.48.0 closes it from three sides:

1. the generated `[trunk-reg]` sets `max_retries = 10000` (≈ 7 days of retrying)
   plus fatal/forbidden retry intervals, so the terminal state effectively
   cannot arise;
2. the link-health poller watches the registration every cycle, publishes
   `sensor.switchboard_trunk_health`, and **auto-sends a re-register** if it
   finds it Rejected and Asterisk is not known to be retrying within 5 minutes,
   or Unregistered at two checks in a row
   (via the native `PJSIPRegister` AMI action — v0.48.0 used the `Command` CLI
   bridge, which none of the add-on's AMI accounts is authorised to run, so that
   recovery was inert until v0.49.0);
3. if the registration stays down for 2 consecutive cycles, a persistent
   notification fires; it says a re-register was sent only when that check
   sent one. Recovery does **not** dismiss it: the poller posts a
   *second* notification ("outside line recovered") under the same
   `notification_id`, which **replaces** the outage entry in the notification
   list. You are left with a recovery notice to dismiss yourself. An alert
   raised by v0.130.9 or later is kept across an add-on restart, and its
   recovery is retried for up to 7 days, so a line that recovers while the
   add-on restarts, or while Home Assistant is away, still replaces the outage
   entry
   ([Health monitoring](health-monitoring.md#link-health-link_health_)).

**Unregistered** is usually a state of seconds: Asterisk makes its first attempt 1
to 10 seconds after a start, and a re-register first un-registers the line, then
registers it 1 to 10 seconds later. If the provider has not answered the
un-register by then, Asterisk drops the new registration, and an answer after that
leaves the line Unregistered with no attempt scheduled. Before v0.131.1 the poller
left such a line alone, and inbound calls stayed dead until a restart. One reading
cannot tell the two apart, so the re-register is sent from the second check in a row,
not counting the checks 15 seconds apart after a start (10 minutes at most with the
default `link_health_interval` of 300 seconds, 12 after a start). It is repeated at
each check, never more often, for as long as the
line stays Unregistered: a slow provider can leave it so again, and nothing else
would bring the line back. A line un-registered by hand on the Asterisk command
line is therefore registered again too; to run without a registration, set
`registns: false`.

### Registered, and incoming calls still fail

A registration tells the provider where to send calls. Asterisk accepts one only
from an address it knows, and it gets the provider's by looking up `provider_host`
once, when it starts. If that lookup fails, as when the add-on starts before the
network is up after a power cut, Asterisk drops the `[trunk-identify]` section it
was for. The registration recovers by itself and reads `Registered`, and every
incoming call is refused. Before v0.131.1 nothing reported this, and it lasted until
the next restart that found the network up.

The link-health poller now checks for the section each cycle. When it is missing at
two checks in a row, the poller has Asterisk reload the one module that holds it,
which looks the address up again, and repeats that at each check until the section
is there. Checks are 15 seconds apart while the poller warms up after a start, and
`link_health_interval` apart after that. The reload touches no call, phone or
registration. It waits for a second check because Asterisk answers no phone until
its own start is complete, and a reload asked for before then becomes part of the
start.

- `inbound_matched` on `sensor.switchboard_trunk_health` is `true` when the section
  is loaded, `false` when it is not, and empty when it could not be read.
- A line without it counts as down for the outside-line alert, which is raised at the
  second settled check in a row that finds the line down for either reason. The card
  says which it was then. The recovery is posted once the section is back and the
  line is registered.
- A trunk with `registns: false` depends on the same section, so it is checked,
  repaired and alerted on too. It has no sensor.

The address is looked up only at those times. If the provider's host name moves to
another address while the add-on runs, calls from the new address are refused until
the add-on is restarted, and no check reports it.

---
