# Security

Switchboard runs an Asterisk PBX inside a `host_network` Home Assistant add-on:
its ports are reachable directly on your LAN, and it can dial the outside world
through an optional SIP trunk. This document describes the security model, the
threats it defends against, the risks it deliberately accepts, and the handful of
things **you** must configure.

## Reporting a vulnerability

Please report suspected vulnerabilities **privately** by opening a
[GitHub security advisory](https://github.com/tesseractAZ/Switchboard/security/advisories/new)
(Security → Advisories → *Report a vulnerability* on this repository).
Do not open a public issue for an unpatched vulnerability. Include the version, the
component, and a reproduction if you have one. This is a personal open-source
project; expect a best-effort response rather than a guaranteed SLA.

## Supported versions

Only the latest release on `main` is supported. There are no back-ported security
fixes for older versions — update to the current release.

## Automated scanning

Every push to `main` and every pull request into it is analysed by **CodeQL**
(`security-extended`) for both Python and JavaScript, and the tree is re-analysed
weekly. There is **no** dependency-manifest scanning. The runtime dependencies
come from the base image named in `switchboard/Dockerfile`
(`ghcr.io/home-assistant/base:3.21`), from `apk add` / `pip install` inside that
Dockerfile, from whisper.cpp, cloned there at a pinned tag and built, from files
the Dockerfile fetches with `wget` (the whisper model and Asterisk's core
sounds), and from `xterm.js`, vendored in the tree. GitHub's dependency graph
parses none of these, so Dependabot raises no advisories for this repository.
Findings surface in the repository's Security tab, and CI additionally **fails**
on any error-level or high-severity (>= 7.0) result that is not listed in
`.github/codeql-baseline.json` — a small, explicit exemption file (currently 5
rules, each pinned to specific paths) for findings that were reviewed and
accepted, such as the developer-only WP826 tool's `rejectUnauthorized: false`.
The gate fails closed if that file is unreadable, and reports how many findings
it silenced. An upload alone files an alert but does not fail the CodeQL job.
`main` has no required status checks, so a failing gate blocks a merge only when
the person or job merging waits for it. The Dependabot auto-merge below waits
for the CI workflow, not for CodeQL.

Most of the add-on's Python is executed by name. CodeQL's Python extractor
reads the shebang, so the extensionless scripts (`switchboard-config` and its
siblings) are analysed under their own names. Only the `.agi` voice flows need
help — a non-Python extension wins over the shebang — so the workflow stages an
analysis-only `.py` copy of each `.agi` before scanning; those copies exist
solely in CI. An alert against `switchboard-operator.py` refers to
`switchboard-operator.agi`.

### The CI supply chain

Every action the workflows use is pinned by full commit SHA, with its version in
a trailing comment, so a tag moved or re-pointed upstream cannot change the
action code that runs here. GitHub raises no Dependabot security alert for an
action pinned by SHA — alerts cover only actions referenced by version. The pins
are kept current by Dependabot **version** updates instead
(`.github/dependabot.yml`): once a week, on Monday, every pending bump arrives in
one grouped pull request (commit prefix `ci`) that moves each SHA and its comment
together.

Every job also names its runner image, never GitHub's floating `latest` label, so
the operating system a build runs on changes only in a reviewed diff. Every job
runs on Ubuntu 26.04, with native `ubuntu-26.04-arm` runners for the aarch64 image
builds; CodeQL joined them in v0.110.0, retiring 24.04. CodeQL's published system
requirements still list only Ubuntu 22.04 and 24.04, so the CI gate refuses a
Python analysis that does not reproduce at least one of the baseline's known,
accepted findings: an analysis that silently extracted nothing cannot pass as
clean. Pull-request scans are full scans: CodeQL's default "diff-informed" mode,
which keeps a dataflow finding only when it touches a changed line, is turned off,
and the gate refuses a partial result. `tests/test_workflow_runners.py` pins every
job's runner and these checks.

The documentation build takes pandoc from the upstream project's release package
on GitHub, pinned by its sha256, instead of from the runner's apt mirrors. apt
stays the fallback, and the build log carries a warning whenever the fallback
ran. Every apt and dpkg command in every workflow has a time bound, each install
downloads first and only then unpacks, and the bound of every job that installs
packages (and of every documentation job) covers the sum of its steps' bounds.
`tests/test_workflow_apt_bounds.py` pins these.

`.github/workflows/dependabot-automerge.yml` merges that pull request without a
review only when all of these hold:

- the CI workflow — tests, the AppArmor compile and both image builds — passed
  on the pull request's exact head commit;
- the pull request is Dependabot's, still open, targets `main`, and changes only
  files under `.github/workflows/`;
- every `uses:` line it changes is still pinned by SHA with a version comment,
  replaces an action already in use rather than adding one, and keeps that
  action's major version.

Anything else stays open for review, and one major bump leaves the whole week's
group open with it. Some actions (the container-registry login, for one) run
only in the release workflow (`publish-release.yml`), so a green pull-request CI
cannot vouch for a breaking change in them. The merge job never checks out or
runs code from the pull request — it reads the pull request's metadata and diff
through the API. The workflow grants nothing at its top level; its one job holds
`contents: write` and `pull-requests: write`, and it merges with
`--match-head-commit`, so a commit pushed after CI passed is refused. `main` has
no required status checks, which is why this runs after CI rather than through
GitHub's own auto-merge, which would merge without waiting for it.

---

## Security model

Defense is layered. Each subsystem below states what is defended and how.

### 1. The Ingress management dashboard is Supervisor-only

The dashboard runs behind Home Assistant Ingress, but because the add-on uses host
networking, its port (`8099`) is *also* directly reachable on the LAN — which would
bypass Ingress authentication. To close that, a pure-ASGI middleware rejects any
connection whose source IP is not the Home Assistant Supervisor (`172.30.32.2`),
returning **HTTP 403**. This preserves Ingress auth without changing the bind.

**It covers `http` *and* `websocket` scopes, and that is load-bearing.** Until
v0.93.0 this was a Starlette `@app.middleware("http")`, which returns early for
any scope that is not HTTP. That was correct while every route was HTTP and
became a hole the moment the operator console arrived on this port: a WebSocket
route would have inherited no guard at all, putting an unauthenticated terminal
onto the LAN — on the one port that cannot be switched off, because it is the
panel. Any new middleware here must dispatch on the scope type, and the LAN
exemptions below must stay gated behind `scope["type"] == "http"`; a WebSocket
scope carries no `method` key, and reaching for a default would exempt upgrades
outright.

**The allowlist is exactly one address, and must never become a subnet.** The
loopback entries were removed in v0.93.0: under `host_network` that loopback is
the *host's*, shared with every host-network add-on and every process on the box.
It is a location, not an identity. A CIDR would be worse still — the sibling
Z-Wave add-on shipped a check matching the whole `172.30.32.0/23` hassio bridge,
which is where every sibling add-on container lives, so its address term was
always true and the test collapsed to "did the client send a header it chose to
send".

Two narrow, read-only GET paths are exempt so "dumb" LAN devices can reach them: a
speaker announcement WAV for a Home Assistant media player (`/announce/a<digits>.wav`,
the only name form the speaker-announce script writes) and the cordless's remote
phonebook (`/phonebook.xml`, which exposes only the internal extension directory).
The handset announcement clips (`ann-<ext>-<hex>.wav`) are NOT exempt: Asterisk
plays them from disk, and their names are written to the shared-folder ledger, so
exempting them (as before v0.106.0) let anything that could read `/share` fetch the
audio of what was said. A speaker clip is named from 64 random bits (before
v0.111.0, from the speaker script's process id and the clock, a small space a LAN
device could walk) and is deleted five to six minutes after it is written; the
sweep runs at each announcement and once a minute from the web UI, and covers the
handset clips too.
`POST /api/announce/*` is exempt **only** when it carries a valid announce token
(see [below](#5-the-announce-endpoint)).

Every operator action that reaches the Manager checks its extension against the
configured room set, and before building a channel string the Manager helpers
refuse any extension that is not 1–6 digits. Announce and message-waiting also
apply the `^[0-9]{2,6}$` pattern themselves. Hang up and transfer reject channel
names containing CR/LF — so the JSON API cannot be used to inject Manager protocol
lines or smuggle a dial string. Client-facing errors are generic (`forbidden`,
`unreachable`); detail is logged server-side only.

Each refused HTTP request is logged server-side with the client address, the
method, the path (control characters and spaces replaced, truncated, and a
speaker-clip name written as `a<digits>.wav`) and a reason: not from ingress,
missing token, bad token, or LAN announce is off. The token, the headers and the
query string are never logged. So that these lines cannot use up the journal rate
limit every container shares, only the first refusal per address and reason in
each 10 minutes is logged in full; the rest are counted and reported in one summary
line, which is also written when the web UI stops. The web server itself (uvicorn)
logs each refused WebSocket handshake with the client address, the request's path
and its query string. It logs each malformed HTTP request as `Invalid HTTP request
received.`, with no address or path. Neither line is rate-limited.

### 2. The Asterisk Manager (AMI) is loopback-only, split into two accounts

The Manager socket that the dashboard, console, and monitors use is bound to
`127.0.0.1:5038`, and each account's access list denies every address before it
permits loopback. Each account's password is a **fresh 24-character random secret
generated on every boot** and written only to the generated config and one file
per account under `/run/switchboard` — never to `/data`, `/share` or `/config`, so
never into a backup. Both sit in the container's own writable layer, not in RAM:
`/run` is not a tmpfs here. That layer is discarded when the Supervisor recreates
the container, which it does at every add-on start.

Since v0.109.0 there are two Manager accounts, and no account holds both
`originate` and `system`. With `system`, Asterisk lets an `Originate` run the
`System`, `Exec` or `AGI` application and lets `Getvar` evaluate `SHELL()`. The
single account before it held both classes, so one secret could both place calls
and run programs.

| Account | Write classes | Used for | Credentials file |
|---|---|---|---|
| `switchboard-call` | `originate`, `call` | test-ring, connect, page, wake-up, announce, hang up, transfer, device and codec reads | `/run/switchboard/ami-call.env`, root only (`0600`) |
| `switchboard-status` | `system` | the status poll (endpoints, contacts, channels), trunk registration status and re-register, whether the trunk's calls are recognised and the reload of the one module that does it, message-waiting | `/run/switchboard/ami-status.env`, root and the `asterisk` group (`0640`) |

**What the split guarantees:**
- **Neither account can run a program through the Manager.** The call account has
  no `system`, so Asterisk refuses an `Originate` of `System`, `Exec` or `AGI` and
  a `Getvar` of `SHELL()` or `EVAL()`. The status account cannot originate and
  cannot run `Getvar` at all.
- **Neither account holds `command` or `config`,** so the CLI `Command` action and
  `UpdateConfig` are refused, and the AppArmor profile write-locks the
  configuration in any case.
- **The call account cannot read configuration through `Getvar`.** The dialplan
  functions that read configuration files, configuration objects and the process
  environment (`func_config`, `func_sorcery`, `func_env`) are not loaded; nothing
  in the add-on uses them.
- **Neither account subscribes to events** (`read = none`). Every list reply
  arrives in the action's own response.
- **A refused action is an error,** not an empty board.
- **Hang up and transfer accept only a real channel name.** Asterisk's
  `/regex/` form, which would end every matching call, is refused.

**What it does not:**
- **Both secrets are also in `manager.conf`** (`0640 root:asterisk`), which
  Asterisk must read. The `asterisk` user can therefore read both secrets. The
  credentials files' modes decide only which of the add-on's own services read
  each copy.
- **`system` also reads Asterisk's configuration.** The status account needs it
  for the PJSIP status, notify, register and reload actions; Asterisk has no
  narrower class for them. With it, a status session can read the configuration Asterisk
  holds, including the call secret and the SIP passwords. Status sessions carry
  only fixed actions and digit-checked extensions.
- **The call account can originate into any dialplan context the add-on
  generates.** The add-on pins each origination to a fixed target (below), but
  Asterisk does not restrict the account to those targets.

Every origination the add-on places is pinned to a **fixed internal target**.
Test-ring, connect and page come from the web app or the operator console,
announce from the web app (its retries from the wake-up scheduler), and wake-ups
from the wake-up scheduler:
- test-ring runs a fixed `Playback` to a known room;
- connect, wake-up, page and announce originate into a fixed internal dialplan
  context (`rooms`, `wakeup-deliver`, `page` and `switchboard-announce-play`
  respectively).

Announce moved off `Playback` in v0.57.0 so that it has a hangup extension and
therefore a quality record; the target is no less fixed for it. Every extension
the web app or console sends is checked against the configured room set before
the call. A wake-up's room is checked when it is set (the web app and the console
take it from the configured room set; dial 32 uses the calling phone's own
extension), and the scheduler rings it only when Asterisk lists it as an idle
PJSIP endpoint. So an origination can only ever ring an internal phone. It cannot
be steered into an outside call even with the privilege. Hang up refuses
Asterisk's `/regex/` channel form, which would end every matching call.

### The SIP listener (`5060/udp`) and the resident recognizer

The largest LAN surface is Asterisk's SIP listener on `5060/udp` (the add-on
runs with host networking). Every room endpoint has its own secret — a REGISTER
must authenticate against that room's `secret`, and there is no anonymous or
guest endpoint. The one exception is the trunk, when enabled: its endpoint has no
inbound credentials, is matched by the provider's address (`[trunk-identify]`),
and its `from-trunk` context can only ring room phones. Live call audio uses the
`rtp_start`–`rtp_end` UDP range. This is a LAN-only surface by deployment
(nothing here should ever be port-forwarded); the per-room secrets are the
authentication boundary, which is why the placeholder `change-me-…` secrets
must actually be changed. Since v0.112.0 every room endpoint also carries an
address ACL: a request from, or a contact at, an address outside the private
ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) is refused, so a room
secret, including that of a room whose phone has never registered, is useless
from outside even where the port is reachable. The trunk has its own endpoint
and is not affected. Asterisk's internal database
(`astdb.sqlite3`, which holds each phone's registered contact) is kept in
`/data/state`, so it is in add-on backups.

The resident speech recognizer (`whisper-server`) binds `127.0.0.1:8126` and
runs unprivileged. Under host networking, a LAN-visible bind would expose an
unauthenticated inference server, so the loopback bind keeps it off the LAN. It
does not keep it from other host-network add-ons or processes on the host: they
share that loopback and need no credential to use it.

### 3. Secret handling & scrubbing

- Generated config files that contain cleartext secrets (SIP passwords, the AMI
  secrets) are written **`0640` via `os.open`** (no world-readable umask window),
  owned by group `asterisk`.
- Each room is validated before it's written: a missing/duplicate/all-zero or
  non-2–6-digit extension is skipped, and a secret containing control characters,
  `;`, or leading/trailing whitespace is rejected (Asterisk would silently truncate
  `a;b` to `a`). Trunk credentials are charset-validated and **fail closed** (the
  whole trunk is skipped) on the same risks. Display names are stripped of control
  characters, `"`, and `;` before entering quoted caller-ID/comments.
- **No secrets in logs.** Validation failures log the extension only, never the
  secret, and with `res_security_log` not loaded there is no per-REGISTER flood.
  Logs are not free of personal detail, though, and where each one goes matters.
  There are three destinations:

  | Destination | Carries | Kept | Readable from outside the add-on |
  | --- | --- | --- | --- |
  | Add-on journal: Asterisk's console, plus the stdout and stderr of every service (except whisper-server's stdout, which is discarded) and the stderr of every voice script | notice, warning, error; with `log_level` `info` (the default), `debug` or `trace`, also **verbose** — the full dialplan trace, every dialled and calling number included. Trunk registration retries with the SIP account and the provider's host; with `debug` or `trace`, also every trunk REGISTER attempt with the SIP account. Failed qualifies with each phone's LAN address (errors, so at every level); with `info`, `debug` or `trace`, also each phone's registration and reachability lines with its LAN address. Recognised speech when `assistant_transcripts` is `true` (see below). With `info`, `debug` or `trace`, also the host's LAN IPv4 address and its IPv6 address, which res_pjsip logs at every Asterisk start (`Local IPv4/IPv6 address determined to be`). At every level, the web UI's refused-request lines: the address, method and path (speaker-clip names masked) of the first refused HTTP request per address and reason in each 10 minutes, then a count | a few days, **across a host reboot** | **yes** — to anyone with Supervisor log access (the add-on's Log tab and the Supervisor logs API) |
  | `/data/state/asterisk.log` | notice, warning, error, **verbose** — the full dialplan trace, numbers included | trimmed at boot past 8 MB | **no**, except inside an add-on backup |
  | `/share/switchboard/asterisk.log` | notice, warning, error — **no verbose**, and scrubbed (below) | trimmed at boot past 32 MB | **yes** |

  **The journal is the widest of the three, and it is not short-lived.** Earlier
  comments in this code described it as held in memory and gone within hours or
  at a reboot. On a running system the Supervisor still served the previous
  boot's add-on log 30 hours after a host reboot. How far back it reaches
  depends on how much the whole host writes: two and a half to four days has
  been measured. Treat everything in its row as readable by any Home
  Assistant administrator for that long. A `log_level` of `notice` or above
  takes the verbose trace off the console; it changes neither file. That has
  been true only since v0.107.0. Asterisk always sends verbose lines to its
  console and drops there the ones above its `-v` count, and until v0.107.0 it
  started with `-vvv` at every `log_level` — so the trace, numbers included,
  stayed in the journal at `notice` and above while this document said
  otherwise. Those levels now start it without `-v`; verified on Asterisk
  20.11.1, its console then prints no verbose line above level 0 — none of the
  dialplan trace and none of the numbers in it. Level 0 is the one exception:
  Asterisk prints those lines at any `-v`. Asterisk writes a few of its own
  start-up and shutdown messages there, and until v0.107.0 the add-on wrote its
  per-call `[rtpqos]` summary and `Operator dial` lines there too; they are now
  level 1, so they leave the journal with the trace and stay in `/data`.

  The `/data` copy is configured `notice,warning,error,verbose(3)` (`verbose(2)`
  until v0.107.0), and the level number does not do what it appears to: it
  filters nothing that reaches the file. What it does do is hold the level
  Asterisk produces verbose lines at, so the file keeps its verbosity-3 lines
  even when the console runs without `-v`. The verbose class was added in
  v0.84.0 to keep endpoint reachability — `Endpoint <n> is now Unreachable`
  (verbosity 2) and the `Contact <n>/… is now Unreachable` line beside it
  (verbosity 3; earlier text here called it verbosity 2). Until then the durable
  log did not keep it:
  across twenty-five days it held no record of whether the phones were
  reachable, so the 119-second outage of all eight wired ports on 2026-09-01
  could not be investigated from the copy that survives. The expectation was that
  `verbose(2)` would stop short of the verbosity-3 dialplan trace. It does not —
  Asterisk's per-channel level does not filter those lines. On a running system
  the file held 2,043 `pbx.c: Executing` lines over eight days and 16 lines
  carrying a complete outside number when that was first counted; counted again
  on 2026-09-15 the same file held 2,385 and 18. The figures move because the
  file rolls — the shape does not. So the private copy carries the whole
  call flow; it is kept because the link-health poller reads the reachability
  lines from it. The file is cut at boot to its newest 4 MB (half the cap),
  starting at a line boundary, whenever it passes 8 MB. The `/share` copy is
  capped the same way at 32 MB, keeping its newest 16 MB — and until v0.100.3
  that cap **emptied the file** instead, which would have discarded the whole
  readable history the first time it fired.

  Of the two files, the `/share` copy is the one to reason about: `/share` is
  host-mounted, readable by anything with access to the shared folder, and
  captured in any backup that includes the Share folder (which the Supervisor
  archives separately from this add-on's own data).

  **Since v0.94.7 it carries no verbose class at all.** It used to, on the
  reasoning that the link-health poller reconstructs endpoint outages from
  `Endpoint <n> is now Unreachable` — a verbose line — so moving the class to
  `/data` would blind that detector. That reasoning was sound and the conclusion
  was wrong: the fix was to repoint the poller at `/data/state/asterisk.log`
  (`ENDPOINT_LOG_PATH`), which it can read because it runs as root inside the
  container, and to take verbose off the readable copy entirely. The detector
  kept working and the dialplan trace stopped being published.

  **The readable copy is scrubbed at boot, and then every poll** (v0.100.4,
  v0.100.6). Four things are taken out of it, and nothing else removed either:

  - **Any `VERBOSE` line.** v0.94.7 stopped writing them here, and removed
    nothing already written. On the deployment this was found on, the readable
    copy still held 6,613 verbose lines — 58 carrying a telephone number — two
    days after the fix. Closing a tap does not drain the bucket.
  - **The user part of every `sip:<user>@` URI**, on any line. The one this is
    for is the SIP account in a trunk registration URI, and it is not
    historical: a trunk registration retry writes the full URI at **WARNING**, a
    class this channel still carries, so it returns on the next hiccup. Masked
    rather than dropped — that line is how you learn your trunk is flapping. A
    phone's contact URI on a failed-qualify line loses its user part (the
    extension) the same way; the AOR at the end of that line still names the
    phone.
  - **The trunk provider's host** (v0.119.3). Until then it was kept, on the
    reasoning that it made the retry line diagnostic and identified nobody. A
    provider's host is usually a regional point of presence, often named for a
    city, so it can say roughly where the house is. Two rules take it out:
    every occurrence, on any line, of the host name set in
    `trunk.provider_host` and `trunk.from_domain` (read from the add-on
    options and the options overlay, with any `sip:` scheme, port or trailing
    dot taken off, compared without regard to case, matched only as a whole
    host name), and, on a trunk registration line, the host name in every
    `sip:` URI, so a host the options no longer name goes too. The port, the
    masked account, the retry interval, the severity and the source stay, so
    the line still says the trunk's registration failed and how. An address,
    whether set in those options or in that position, is left to the rule
    below.
  - **Private (RFC 1918) IPv4 addresses** — `10.0.0.0/8`, `172.16.0.0/12`,
    `192.168.0.0/16`. A failed qualify is logged at **ERROR** with the phone's
    contact URI, and that URI carries the phone's LAN address. The port and the
    AOR survive, so the line still says which phone. Public addresses are left
    alone: a provider's address is diagnostic and has the same shape as a
    household's public one, and no public address of the household has been
    observed in this log. IPv6 is not handled; the phones register over IPv4.

  **Why every poll, not only at boot.** v0.100.4 scrubbed at boot alone, and a
  boot-only scrub has a window as long as the uptime: on the deployment it
  shipped to, a trunk registration retry wrote the account nine and a half hours
  after the boot that had scrubbed the file, and it stayed. The boot pass now
  removes what an earlier build or run left behind; the link-health poller
  repeats the pass on every poll (`link_health_interval`, 300 s by default),
  reading only what Asterisk has appended since. With `link_health_enabled:
  false` that service runs the scrub alone, every 300 s, instead of idling. The
  exposure window is one poll interval, not one uptime.

  **How the two passes write.** Both write in place, because Asterisk holds the
  file open for append and a rename would strand its handle on an unlinked file.
  They differ in whether anything may move:

  - **At boot**, before Asterisk starts, lines move. `VERBOSE` lines are removed,
    the account becomes `sip:***@`, the trunk host `<trunk-host>` and an address
    `<private-ip>`.
  - **Every poll**, while Asterisk is appending, nothing moves. Each mask is
    exactly as long as what it covers and is written over those bytes alone; the
    file is never truncated and never written past what the pass read, so a line
    Asterisk appends at the same moment cannot be cut or overwritten. An account
    becomes `sip:`, one `*` per character, then `@`. The trunk host becomes
    `<host`, `*` up to the host's length, then `>`; a host of five characters
    or fewer becomes one `*` per character. An address becomes `<ip`, `*` up to
    the address's length, then `>`, so `192.168.1.71` reads `<ip********>`. A
    `VERBOSE` line keeps its timestamp and is `*` to the end. A same-length
    mask keeps the length of what it hides, and nothing else; the next boot
    pass turns each into the forms above, except the all-`*` form of a short
    host, which keeps its length.

  In 0.100.6 the per-poll pass used the boot pass's rewrite, guarded by one
  re-check of the file size. That check covered only the moment it ran: a line
  appended after it and before the file was cut back to length would have been
  lost from this copy, though never from the private one. A line Asterisk is
  still writing is left untouched until it is complete.

  **Root writes in a directory the `asterisk` user can write.**
  `/share/switchboard` is owned by `asterisk` and group-writable, and whatever
  can write the shared folder from the host can add entries to it as well. These
  write there:

  | Writer | Runs as | What it does there |
  | --- | --- | --- |
  | Backup hooks (`backup_pre`, `backup_post`) | root | append to `backup-window.jsonl`; the pre-backup hook also trims it to its newest half once it passes 256 KiB |
  | Boot pass (`switchboard-config`) | root | add group-write and hand ownership to `asterisk` on every file; trim and scrub `asterisk.log` |
  | Call-quality script (`switchboard-callqos`) | `asterisk` | append to and trim `callqos-outcomes.jsonl`; append to `delivery-outcomes.jsonl` |
  | Link-health poller (`rtpmon`) | root | scrub `asterisk.log`; append to and trim `heartbeat.jsonl` |
  | Wake-up AGIs | `asterisk` | append to `delivery-outcomes.jsonl` |
  | Wake-up scheduler, web UI, operator console | root | append to `delivery-outcomes.jsonl` |

  Every append to `delivery-outcomes.jsonl` also trims it and adds group-write.
  Each of these opens the file without following a symbolic link, refuses
  anything that is not a regular file, and does the rest through that open
  descriptor. A link planted in place of one of these files makes the write,
  trim, chmod or chown fail, rather than land on the file the link points at. A
  heartbeat record that fails this way is logged, and so is a delivery record
  from the web UI, the wake-up scheduler, the operator console or the phone's
  wake-up menu. One from `switchboard-callqos` (detached, its output on
  `/dev/null`) leaves no line. An `answered` or `spoken`
  record from the wake-up delivery AGI is printed to that script's stdout, which
  Asterisk reads as AGI commands, not to the journal; its record of how a ring
  ended is logged. The wake-up
  reconciler treats a delivery ledger that is not a regular file as unwritable,
  and declines to judge the ring rather than escalate it. Asterisk's own logger
  is outside this: it opens `asterisk.log` by name, as `asterisk`.

  Not every reader of `delivery-outcomes.jsonl` takes the same care. The web
  UI's pre-announce duplicate check, and the wake-up scheduler's content check
  just before it replays an announcement, open it the guarded way and read at
  most its newest 256 KiB. The scheduler's other reads do not. On every poll
  (20 seconds), as root, it opens the file by name and reads it whole. That read
  follows a link. A FIFO planted in place of the ledger blocks it, and with it
  the scheduler loop, wake-up calls included, until another process next opens
  the ledger for writing. The passes that act on what was read (judging a
  wake-up ring or an announcement, choosing a retry) first confirm with `lstat`
  that the ledger is a regular, writable file, and stand down otherwise, so a
  planted link makes them do nothing rather than act on whatever the link
  points at.

  The scrub rewrites the live `/share` file only. The private copy in
  `/data/state/asterisk.log` keeps all four in full — that is the whole reason
  the two copies differ — and so does the add-on journal, which carries the
  VERBOSE lines at `log_level` `info`, `debug` or `trace`. The scrub touches
  neither of those, nor any backup taken before a line was scrubbed.

  What this means in practice: **since v0.94.7 the dialplan trace is no longer
  published to the shared folder, and the recognised speech never was.** It does
  reach the add-on journal. Speech-recognition output is written by the voice
  scripts to their own stderr, which never passes through Asterisk's logger —
  verified on a running system, both `asterisk.log` copies contain zero
  transcript lines — and that stderr is the journal. With
  `assistant_transcripts: true` (the default) those lines quote what was heard
  at the operator, the wake-up menu, home automation, dial-a-status, the
  directory, the speaker announcement (`announce_ext`) and the assistant, and
  the assistant's reply when its voice fails.
  With `false` they carry the outcome and the length of what was said, and no
  words. A policy the scripts cannot read counts as `false` for the journal.
  The voice assistant's own record goes to `/data/state/assistant.jsonl`, which
  is not readable from outside at all and is not mirrored to `/share`. A test
  in `test_privacy_invariants.py` fails the build if an AGI script sends
  Asterisk a `VERBOSE` or `NOOP` command. A verbose line lands in
  `/data/state/asterisk.log` and, at `log_level` `info`, `debug` or `trace`, in
  the journal; the `/share` copy has carried no verbose class since v0.94.7.
  That test scans the `.agi` files only, not `agi_speech.py`, and does not
  catch an `EXEC Verbose` or `EXEC NoOp`. Another test fails the build if a
  voice script writes recognised text to stderr outside that policy.
- **The other files in the shared folder.** Three JSONL ledgers sit beside the
  readable log. `callqos-outcomes.jsonl` mirrors the call ledger in `/data`;
  `delivery-outcomes.jsonl` and `heartbeat.jsonl` exist only here, and the
  wake-up scheduler and the web UI act on `delivery-outcomes.jsonl` (see above).
  They are exactly as readable, and as backed up, as that log:

  - `callqos-outcomes.jsonl` — one row per call leg: time, extension, the kind
    of call (`tag`, which is `emergency` for a call to an emergency number),
    duration and the audio-quality measurements. An `ext` longer than an
    extension, which is how an outside number arrives, keeps only its last four
    digits and is marked `ext_redacted`.
  - `delivery-outcomes.jsonl` — every wake-up and announcement outcome: time,
    extension, the wake-up time (`hhmm`) and the announcement's sound name. Since
    v0.106.0 announcement rows also carry `digest`, a 12-hex **keyed** tag of the
    audio (an HMAC under a random key kept in `/data/announce-tag.key`, readable
    by the add-on only), so the add-on can recognise its own repeated
    announcements without the shared folder revealing what was said: a plain
    hash of predictable speech would let a reader confirm a guessed sentence.
    The web UI now READS this file before it announces; it opens it without
    following links, reads at most the newest 256 KiB, and treats a file it
    cannot read, or one full of lines that do not parse, as no answer.
  - `heartbeat.jsonl` — one row per link-health cycle: how many phones were
    reachable, which extensions were down or changed state, round-trip times,
    and the trunk's registration state.

  None of them carries an address, a SIP account or an unmasked telephone
  number. Together they do record a household's routine: when each room's
  wake-up is set for, and when a room placed an emergency call. A fourth file,
  `backup-window.jsonl`, carries only the time the Supervisor began and finished
  copying this add-on's own data in each backup (when a backup includes `/share`,
  it is archived after every add-on in that backup) and how many files were
  flushed before it.
- **Home Assistant sensor attributes.** Each `sensor.switchboard_link_<ext>`
  carries its phone's LAN address as `contact_ip` — the cordless's IP
  auto-follow reads it back from there — and
  `sensor.switchboard_cordless_health` carries the cordless's Wi-Fi network name
  as `wifi_ssid`. Both are visible to every Home Assistant user, kept in the
  recorder's history, and included in Home Assistant backups.
- `/data/options.json` (which holds the SIP secrets, trunk secret, and announce
  token) stays root-only; runtime state that the voice AGIs need is written to a
  separate `asterisk`-owned `/data/state` directory instead.

### 4. Home Assistant access

Light, scene and media-player control, state reads (thermostats included) and
sensor/notification pushes use the add-on's own `SUPERVISOR_TOKEN` through the
Supervisor's Core proxy — there is **no separate
stored credential**. Generic service calls are restricted to an allow-list of
domains (`light`, `scene`, `media_player`, `tts`, `climate`), the service name must
be `[a-z_]+`, and every entity ID is domain-validated before a call is made.

**The token stays with the root services** (since v0.110.0). It grants the whole
Home Assistant Core API (`homeassistant_api: true`). Asterisk, its AGIs, the speech
recognizer and every program the dial plan runs are the `asterisk` user, the
processes that handle callers' audio and input, and they no longer hold it:

- they start with `SUPERVISOR_TOKEN` and `HASSIO_TOKEN` removed from their
  environment;
- the copy s6-overlay keeps of every container variable,
  `/run/s6/container_environment`, is made readable by root only at boot. It
  shipped world-readable (`0644`), so before v0.110.0 any of those programs could
  read the token from it.

What they still need from Home Assistant they ask a root broker for, over a Unix
socket that only root and the `asterisk` group can open (`/run/switchboard/ha.sock`,
`0660`; a loopback TCP port would be reachable from the whole host under host
networking). The broker forwards only the requests those programs make, each with
its arguments checked, and refuses and logs anything else:

| Request | What the broker accepts |
|---|---|
| Reads | the API status ping (`GET /`), one entity's state, all states, the fixed lights template, the home location, a calendar's events in a date range |
| Lights | `light.turn_on` and `light.turn_off` on one `light.` entity |
| Scenes | `scene.turn_on` on `scene.` entities |
| Announcements | `media_player.play_media` of this add-on's own clip URL on `media_player.` entities |
| Assistant | Home Assistant's built-in local conversation agent only |
| Pushes | `sensor.switchboard_last_call`, and a persistent notification |

State and configuration reads are trimmed before they are returned: a state
carries only its entity, its value, and the two attributes the callers use (a
name and a current temperature), so no camera access token, picture URL or
tracker coordinate passes; the configuration read carries only the home's
coordinates and temperature unit. The calendar read is returned as Home
Assistant sends it: every field of the events in the asked range. An
announcement must be this add-on's own clip URL, on this host's web UI port.

Everything else the token allows (other services and domains, `tts` and `climate`,
mobile push, configuration, the event bus, history, the Supervisor API) is out of
reach for those programs. One request on the list carries real reach of its own:
the conversation agent acts on whatever entities are exposed to Assist, as it does
for anyone who speaks to it.

### 5. The announce endpoint

`POST /api/announce/{ext}` speaks a clip onto a room handset. Over the LAN it is
allowed **only** when the `X-Announce-Token` header equals your configured
`announce_token` (compared in constant time). If that option is blank (the default), **LAN announce is disabled**
and only the Supervisor can call it. The extension must be a configured room; the
`{text}` is capped at 500 characters; the `{url}` branch accepts only `http`/`https`,
rejects loopback / link-local / reserved hosts (SSRF guard), does not follow
redirects, and caps the fetched body at 5 MB. The file server that returns the
rendered clip enforces a strict filename pattern plus a realpath-containment check
against path traversal.

---

## Toll-fraud (the trunk threat model)

The SIP trunk is where the internet meets your phone bill. When a trunk is enabled,
these defenses are generated automatically:

- **Blocked prefixes.** International (`011`) and premium `1-900` numbers are
  matched *before* the general outbound rule and routed to congestion, in both
  dial modes. Prefix-dial mode additionally blocks a bare `900`; direct-dial mode
  does not need to, because its outbound pattern (`_1NXXNXXXXXX`) requires the
  leading 1 and never matches a bare 10-digit number.
- **Dial-flag hygiene.** Inbound calls carry no transfer or feature flags, only
  `r` and a `b()` pre-dial handler that tags the call with the outside-line ring,
  so an outside caller is not given the in-call `##`/`*2` DTMF transfer/feature
  codes on the inbound call itself. Once a household phone transfers the caller
  onward (to a room, or to the operator, which connects them itself or through
  the directory), the `Dial` that next rings a room carries `T` and the caller
  can key `##`/`*2`, but only into the internal-only transfer context below. Outbound calls use `rT` — your internal
  caller may transfer, but the far PSTN party may not invoke your feature codes.
- **Internal-only transfers.** DTMF transfers resolve in a dedicated context that
  contains only internal room extensions (plus the operator) and has **no outbound
  rule and no catch-all**, so a transferred-in outside caller keying `## 9 1 900…`
  matches nothing and the transfer fails cleanly. The transfer context is stamped
  as an inherited channel variable so it survives Asterisk's blind-transfer
  masquerade.
- **Origin guard.** Outbound origination is refused when the originating channel is
  the trunk endpoint itself — a version-independent backstop.
- **Dialled-number filter** (since v0.110.0). Only digits, `*` and `#` reach the
  trunk `Dial`, and only digits reach a room `Dial` or the test that decides it is a
  room; a dialled string from which the filter removed anything is refused. The
  outbound pattern in prefix mode (`_9.` with the default `dial_prefix`) and the
  room pattern (`_X.`) end in `.`, which matches any character, and `Dial` reads
  `&`, `/`, `@` and `,` in its argument, so before this a dialled string was
  passed through as written. `+` is not allowed: it would bypass the `011`
  international block.
- **The operator keeps outside callers out of the house** (since v0.110.0). A
  transferred-in outside caller can still be connected to a room, ask the directory
  or hear the clock. Asked for lights, the status readout, an announcement or a
  page, they get the operator's goodbye. The operator identifies a room by the
  channel's PJSIP endpoint, which configuration sets, never by caller ID, which the
  caller sets, and asks again after the operator's speech step, because an attended
  transfer completed meanwhile can put a different caller on the line. Each house
  feature checks again when it starts. The message-waiting clear used to put
  caller ID into a shell command line.
- **REFER rejection.** The trunk endpoint sets `allow_transfer = no`, so a
  provider-side / remote party can't REFER Switchboard into an outbound leg. (Room
  endpoints keep transfer enabled so the cordless's Transfer button still works.)
- **Caller-ID sanitization.** Attacker-controlled inbound caller-ID is filtered to
  phone characters before it reaches logs and HTML-escaped before the dashboard
  renders it.

---

## Accepted LAN-local risks

These are deliberate design choices, documented here so you can decide whether they
fit your network. Where the add-on can flag one at start-up it does — the web
terminal logs a NOTICE when it does not start for want of a valid
`console_users` entry, and its bind when it does; the SSH console logs its bind, its host-key
fingerprint and how many console users can log in, with a WARNING when none can;
and, when the device-health monitor runs with a `cordless_password` set, a blank
`cordless_cert_sha256` prints a NOTE — but the
AppArmor and developer-tool items are structural and emit no start-up line, so
this list is the record of them.

### The SSH operator console (`:2300`) and web terminal (`:8100`)

**No unauthenticated network listener remains for the board.** Since v0.114.0
the operator console board listens only on the Unix socket
`/run/switchboard/console.sock`, owned by root and created mode `0600` (the umask
is set before `bind()`, so the socket is never looser, even briefly). Where the
kernel reports the peer's uid (`SO_PEERCRED`), a client running as any other uid
is refused as well. Its three clients connect there: the SSH service, the
standalone web terminal and the Ingress console. Each one guards its own door.
The telnet listener on `:2300`, which had no login, is gone, and that port now
speaks SSH. That is also why the board and the Home Assistant broker listen on
Unix sockets rather than loopback ports: under `host_network`, `127.0.0.1` is
shared with every host-network add-on and process on the machine. For the same
reason, since v0.125.0 the standalone web terminal (`:8100`) starts only when
`console_users` has a valid entry: before, with the shipped defaults it ran on
`127.0.0.1:8100` with no login, so any of those could drive the board through it.

All three can ring, connect, hang up, transfer, page, set message-waiting, and
control lights. Each caps its own sessions (the web terminal 5, the Ingress
console 5, SSH 16 connections), the board caps them all together at 32, and a
session with no input for 15 minutes is reclaimed.

**SSH (`:2300`).** `console_bind` defaults to `0.0.0.0` since v0.114.0, because
every SSH login needs a password:

- **Password login only**, against `console_users`, read by the web terminal's own
  parser. There is no public-key, keyboard-interactive, host-based or GSSAPI
  login, and no anonymous or default account. While `console_users` has no valid
  row, **every login is refused**. That includes a value that fails to parse.
  Since v0.125.0 the web terminal fails closed the same way: without a valid
  row it does not start.
- **A per-address throttle, charged before the password is checked**: 5 attempts
  per address in any 300 s, and for IPv6 also 30 per `/64` in that time, which
  one host rotating through addresses meets (since v0.128.0).
  It is the web terminal's rule, with a separate count.
  A connection also gets at most 3 password attempts.
- **Caps before the handshake**: at most 16 connections in total and 4 per
  address, applied when the TCP connection arrives, before the SSH version
  exchange. Refusals are logged at most once per 30 s, with a count. A connection
  has 60 s to log in. An authenticated one is closed after 15 minutes without
  input, or after 30 s if the client stops reading.
- **One interactive shell per connection.** Refused: running a command (exec),
  subsystems (sftp), scp, local and remote TCP and Unix-socket forwarding, tun/tap,
  agent and X11 forwarding, and a second session on the same connection.
- **The host key** (ed25519) is at `/data/ssh_host_ed25519_key`, mode `0600` from
  creation; a looser mode found at start-up is set back to `0600`. `/data` is in
  add-on backups, so **every backup carries the private host key**, and anyone
  holding a backup could present the console's host key.
- **Logs**: no log line carries a username, a password or a command line, and
  asyncssh's own logger is held at WARNING, below which it names users. Client
  addresses are logged when a connection is refused at the caps (at most one
  line per 30 s, carrying a count of the refusals since the last line), with
  every successful login, and with failed or throttled logins and the no-users
  refusal (at most one line per address and kind per 60 s, with a count of
  those held back). Later lines about an authenticated connection (a refused
  request, an idle close, its end) carry it too. An admitted connection that
  closes without trying a password leaves no line.
- **The process** runs as root (it reads the host key and holds the passwords)
  under the add-on's main AppArmor profile, and is started without the Supervisor
  token. The `console_users` passwords reach it through an environment variable,
  as they reach the web terminal, so root in the container can read them from
  `/proc/<pid>/environ`. Its SSH version banner names AsyncSSH and its version.

**The web terminal (`:8100`)** has defaulted to loopback since v0.94.0
(`console_web_bind: 127.0.0.1`), and since v0.114.0 a blank `console_web_bind`
also means `127.0.0.1`: it no longer falls back to `console_bind`, which is now
the SSH bind and defaults to every interface. An upgrade keeps whatever bind is
already stored in its options. Loopback here is the **host's** loopback, so on
the default bind any host-network add-on or process can reach `:8100`; since
v0.125.0 what it reaches always asks for a sign-in. The terminal's same-origin
WebSocket gate also blocks cross-site drive-by hijacking of a signed-in session.

**The web terminal requires a login**: both its page and its WebSocket require a
session signed in against `console_users` (username + masked password), with
per-address throttling of failed attempts. Since v0.125.0 it does not start
without a valid row: an empty `console_users`, a value that fails to parse, and
a list whose rows all miss a username or a password (such rows are dropped) each
leave it idle, with a NOTICE saying so in the start-up log. Before, each of
those ran it with no login at all. When it does start, the log line reads
`login gate ACTIVE (n user(s))`. **No login-free network path to the board
remains.**

**Prefer the Ingress console.** Since v0.93.0 the same terminal is served at
`/console/` on the Ingress port, where Home Assistant's own session authenticates
it and the guard in §1 pins the caller to the Supervisor. It needs no
`console_users` entry because there is no second front door to protect — which
also means no login to leave disabled. The standalone `:8100` terminal is the
alternative; since v0.125.0 it runs only with a `console_users` sign-in.

**The cost of that move, stated plainly:** the terminal now runs inside the Home
Assistant frontend's *origin*. A cross-site-scripting bug in the console page is
no longer confined to a terminal on its own port — it is an XSS against the HA
session. Besides the page itself, the only files served to it are `xterm.js` and
`xterm.css` (an exact-match allowlist of two filenames) and the two typefaces
`CutiveMono-Regular.ttf` and `Federo-Regular.ttf` (a second two-name table).
There is no directory serving and no path joining on the parameter, which is
the surface that keeps that trade acceptable.

**Mitigations you control:** `console_bind: 127.0.0.1` keeps SSH on the Home
Assistant host. `console_web_bind` stays on loopback unless you change it; the
`:8100` terminal starts only with a `console_users` entry, so wherever it listens
it asks for that sign-in.

`console_enabled: false` stops only the SSH service, and `console_web_enabled:
false` only the standalone terminal; neither alone affects the Ingress console.
With both `false` the board itself idles and `/console/` shows "unavailable".
`console_bind` no longer affects the Ingress console, which reaches the board over
the Unix socket. An install that relied on `console_enabled: false` to turn the
web terminal off as well now runs it after the upgrade; set
`console_web_enabled: false` for that.

### The AppArmor profile is narrowed, not a per-path sandbox

The add-on runs under its own AppArmor profile (`apparmor.txt`). Until v0.108.0 it
granted broad file, signal, capability and network access. It now removes what no
process in the add-on uses, but it still does not list every path the add-on may
touch:

- **Kept broad on purpose: `file,`, `signal,` and `network,`.** No execute is ever
  refused, and no read outside `/root`, `/home` and the paths under *Also refused*
  below. s6-overlay re-reads `/init` when the container stops, and a per-path list
  that misses one read crash-loops the container. With no `abi` line, the host's
  parser (AppArmor 3.1.7) does not enforce network rules in any case.
- **Capabilities are an explicit list:** `chown`, `dac_override`, `fowner`, `fsetid`,
  `kill`, `setgid`, `setuid` and `net_bind_service`. Everything else is refused. That
  includes `net_raw`, which with host networking would let a compromised process
  sniff or inject on the LAN. It also includes the capabilities a later `privileged:`
  grant could hand out.
- **Shipped code is write-locked** for every process, root included: `/usr`, `/bin`,
  `/sbin`, `/lib`, `/init`, and Asterisk's AGI, sound and music-on-hold trees. A lock
  refuses writes, creating, deleting or renaming files, `mkdir`, truncation, hardlinks,
  `chmod` and `chown` there; only timestamps and extended attributes fall outside it,
  and file capabilities are refused through `setfcap` instead. Python bytecode is
  compiled into the image and never written at runtime. Inside the container this
  also means `apk add` and `pip install` are refused, and an AGI or any other shipped
  file cannot be edited in place (`Permission denied`): a change means a new image.
- **The Asterisk configuration has one writer** (since v0.109.0). `/etc/asterisk`,
  `/etc/localtime` and `/etc/timezone` are write-locked for every process, root
  included, except the configuration generator. It runs at boot under a nested
  child profile, `<slug>//switchboard_config`. That child lists exactly the files
  the generator writes and the four capabilities it uses, and it runs no program.
  - Only a root process that runs the generator by its path enters the child.
    Asterisk and its AGIs stay outside it.
  - `/etc/asterisk` belongs to root (group `asterisk`, read-only) from the image
    build, so Asterisk could not rewrite its own configuration even without the
    profile.
  - Before this, Asterisk owned that directory, and the old Manager account held
    the `config` class. A compromised Asterisk process, or anything holding that
    secret (`UpdateConfig`), could rewrite the dial plan. The change would have
    taken effect at the next reload and lasted until the next add-on start.
- **Also write-locked since v0.109.0:** Asterisk's spool (`/var/spool/asterisk`) and
  the s6 init trees (`/command`, `/package`, `/etc/s6-overlay` and s6's legacy
  `/etc` directories). Nothing here records calls, uses call files or keeps
  voicemail. The call-file loader (`pbx_spool`) is not loaded, so a dropped file
  cannot place a call.
- **Asterisk starts as the `asterisk` user with no permitted capabilities.** Until
  v0.108.0 it started as root and switched user itself, which kept root's permitted
  capability set. A compromise of the process that talks to the SIP trunk could then
  have raised `dac_override`, `setuid` or `chown` again.
- **Also refused:** reading `/etc/shadow` and `/etc/gshadow`; writing kernel tunables
  (`/proc/sys`, `/sys`); reading firmware and LSM state; mounting; tracing another
  process; reading or writing under `/root` or `/home`, which nothing in the add-on
  uses. Those two are refused without a record, because an interactive `docker exec`
  shell (`HOME=/root`) tries to keep its history there.
- **Not locked:** `/run` and `/tmp` (s6 runs its service scripts from `/run`), the
  rest of `/etc` (the container runtime bind-mounts `hosts`, `hostname` and
  `resolv.conf` there), and the persistent volumes `/data`, `/share` and `/config`.
  The add-on writes to these, or a wrong rule there would be a crash-loop that the
  add-on log never shows. They are also where anything would persist across
  restarts: the Supervisor recreates the container at every add-on start, so the
  locked trees only matter within one container's lifetime.

How it was verified: each version of the profile was compiled fresh with the host's
own parser and loaded under a test name. An isolated copy of the add-on ran under
it, on its own network and volumes, through:
- boot;
- one call to each feature code;
- the backup hooks;
- service restarts;
- an options change and a full stop and start.

v0.108.0 recorded only its three deliberate write probes. For v0.109.0 the run also
covered the following:
- both Manager accounts, probed action by action;
- every web-app Manager call;
- the message-waiting helper as the `asterisk` user;
- write probes into each newly locked tree, root included.

The status account was refused `Originate`, `Getvar`, `Command` and `UpdateConfig`.
The call account was refused `System`, `Exec` and `AGI` originations, `SHELL()`,
`Command`, `UpdateConfig` and the status actions. The audit journal held exactly the
six deliberate probes, and nothing from the configuration generator's child profile.
After each deployment the profile is confirmed in enforce mode with a fresh write
probe, and the audit journal is read through calls. The CI job `apparmor` compiles
the profile on every change and checks both profile names.
`tests/test_apparmor_profile.py` pins its rules and the image facts they rely on.

Every deny rule except the ones for `/root` and `/home` is `audit deny`, so a firing rule
leaves a `DENIED` record. On HAOS those records go to the host's **audit journal**
(`journalctl _TRANSPORT=audit`), not to `dmesg`. Any record there that names the
add-on's profile means an access the add-on is not expected to make.

### The cordless handset's certificate

The WP826 presents a self-signed certificate that cannot be replaced, so the
device-health monitor and the maintenance tool cannot validate it by chain.
Set **`cordless_cert_sha256`** (obtain it with `WP826_HOST=<cordless-ip> node tools/wp826.mjs fingerprint`)
and the device-health monitor verifies the exact certificate **before**
sending the login (a salted hash of the admin password), refusing to continue
on a mismatch. The
maintenance tool does not read add-on options: it takes the same fingerprint
from the `WP826_CERT_SHA256` environment variable and, since v0.125.0, checks it
on every connection before that connection carries a request, the login
included, refusing on a mismatch. (Before, it checked once on a separate
connection and then sent the login on new connections nobody checked.) Left blank (or, for the tool, unset), the connection
still works but is unauthenticated (the tool prints a warning): a LAN-positioned
attacker could impersonate the handset and capture that hash, then recover the
password offline or relay the login.

### Device tooling accepts a self-signed certificate

`tools/wp826.mjs` is a **developer-only utility** (not shipped in the add-on image)
that administers a Grandstream WP826 cordless over its HTTPS API. The phone presents
a self-signed certificate with no validatable chain, so the tool sets
`rejectUnauthorized: false`, compares the certificate's SHA-256 against
`WP826_CERT_SHA256` on every connection before a request goes out on it
(warning and proceeding unverified when that is unset), and reads its admin
password from a local file, only when a command logs in. This is
an accepted LAN-local risk for a personal device-admin tool and is not part of the
add-on's request path. (CodeQL flags each of the tool's `rejectUnauthorized: false`
settings. The rule `js/disabling-certificate-validation` is listed for
`tools/wp826.mjs` in `.github/codeql-baseline.json` with that justification, so it
does not fail CI, and its alerts are dismissed as "won't fix" in the Security tab,
where they remain listed among the closed alerts.)

---

## What you must configure

1. **Change the default room secrets** (`change-me-101`, `change-me-102`, …) before
   your phones register. Use a strong, unique `secret` per room; the validator
   rejects `;`, control characters, and leading or trailing whitespace.
2. **A `console_users` entry, to use the SSH console or the standalone web
   terminal.** With none, every SSH login is refused and the web terminal does
   not start; with one, both ask for it. The web terminal defaults to
   `127.0.0.1` (`console_web_bind`). An
   upgraded install keeps its stored binds, so check them: a `console_bind` of
   `127.0.0.1` keeps SSH on the Home Assistant host.
3. **To allow LAN-triggered announcements**, set a non-empty `announce_token`;
   otherwise `/api/announce` is Supervisor-only.
4. **Use a strong trunk secret** if you enable the outside line, and set
   `inbound_ext` to route inbound calls where you want them.
