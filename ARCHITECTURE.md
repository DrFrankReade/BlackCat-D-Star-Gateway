# Icom Terminal Mode reflector gateway

## Running implementation

The radio ingress adapter supports public G3 registration by callsign. The station keeps public identities in expiring sessions and consults configured IP reservations first. Public radios complete a route lookup and return the issued route in their PTT header before the gateway can send audio. This confirms receipt of the route reply. The operator's callsign remains self-reported. The enrollment-only LAN and loopback management console use separate access paths.

The station process owns the three local G3 UDP sockets. A `Radio` tracks one terminal's route selections, active transmission and private announcements. `PublicIngress` matches public lookups and media endpoints to these sessions, including multiple terminals behind one public IP. A shared `Room` owns one upstream UDP session, its member radios and its current talker. All three run on the station event loop. The admin HTTP server runs in a separate process. It sends revision-checked changes over a permission-restricted Unix socket.

| Change | Code responsible |
|---|---|
| Terminal framing, echo and paced playback | `terminal/g3.py`, shared by the station and the bench harness |
| Radio registration, membership and TX policy | `station.py` coordinates `terminal/radio.py` and `terminal/room.py` |
| Public terminal ownership and split-IP voice | `terminal/admission.py` attributes the lookup to a radio. `terminal/split_media.py` tracks the return-path proof and private Echo/Info exchange. |
| Upstream protocol fields and packet parsing | `terminal/protocols.py` |
| Station settings, private addresses and versioned directory contents | `terminal/config.py` and `terminal/hosts.py` |
| Admin authentication, forms, pages and station commands | `terminal/admin_auth.py`, `terminal/admin_actions.py`, `terminal/admin_pages.py` and `terminal/control.py` |
| Traffic counters and retention | `terminal/history.py` queues reduced metadata in SQLite and archives PostgreSQL rows into daily totals |

Client transmission to any reflector requires the station's transmit setting, an admitted radio and permission under its moderation rules. Private Echo and Repeater Info are local to the gateway. For new radio commands, cover both the G3 route lookup and the subsequent PTT header. The IC-9700 can normalize URCALL between them.

The image build runs the gateway unit tests. For the full complexity report, use the Linux gateway test environment with its codec and speech binaries, coverage.py 7.6.12 and Radon 6.0.1. Run the suite from the checkout root. The coverage configuration includes production modules that the tests never import.

```sh
export COVERAGE_FILE=/tmp/dstar-coverage
python -m coverage run -m unittest discover
python -m coverage json -o /tmp/dstar-coverage.json
python scripts/complexity.py /tmp/dstar-coverage.json
```

The CRAP score combines cyclomatic complexity and executable-line coverage for each function. High scores can identify tangled decisions as well as important paths the tests never exercise.

## Implementation plan for TALK and direct reflector calls · December 6, 2026

Before this change the station recognized `HOTSPOT`, received `CQCQCQ`, slash destinations and padded repeater destinations, and consumed the first PTT to change rooms. The implemented operating instructions are in the [README](README.md#operate-the-multi-radio-gateway).

| Radio TO | What the operator can do |
|---|---|
| `REF012AL` or the configured seven-spaces-and-`L` shortcut | Key and release to link privately. After confirmation, enter `TALK` in TO to transmit on this radio's selected module. |
| `TALK` or a configured alias such as `RPTTX` | Talk on the current confirmed link. When unlinked or still linking, hear the current status. Existing `HOTSPOT` memories and radios that send `CQCQCQ` use the same route. |
| `REF012A`, `REF012 A` or `/REF012A` | A PTT to the already-linked module can carry voice, text or pictures immediately. With Cowboy Linking enabled, keying a different module selects it and consumes that PTT. |

1. **Recognize the TO field at lookup and PTT.** In `terminal/radio.py`, normalize the compact, slash and padded reflector forms to the same target. Preserve the meaning of all eight positions. For example, `REF012L` selects module L and `REF012LL` explicitly links it. Keep a lookup tied to its originating radio and requested destination so a normalized CQ header can complete that route. A lookup alone leaves the radio's subscription intact. Exercise both UR and RPT lookups and the verified public-radio route in `terminal/admission.py`.
2. **Gate direct selection on Cowboy Linking.** The station checks `cowboy_linking` on each new PTT. When enabled, an admitted PTT naming a different target requests a link for that radio and consumes the entire stream, including when another listener already has the target linked. Validate the directory entry, reflector policy and connection capacity before releasing the old subscription. After both release and confirmation, send the requesting radio its private `cowboy_link` notice. A rejection follows the usual failure path. The next PTT to the confirmed target goes through the ordinary TX policy, floor arbitration and CQ rewrite.
3. **Put aliases in Admin → Settings.** Add a **TALK aliases** field backed by `talk_aliases = ["RPTTX"]` under `[station]`. Keep `TALK` built in. Accept a short list of uppercase-normalized alphabetic mnemonics up to eight characters each. Reject duplicates and collisions with commands, built-ins and reflector addresses on save. Use the existing versioned save and restore path. Apply edits on the next PTT, including cached lookups, while allowing an admitted transmission to finish.
4. **Announce explicit link success privately.** Track the origin of each link request per radio through `station.py` and `terminal/room.py`. Add a dedicated notice in `terminal/notices.py` for a successful explicit radio command, including a repeat command for an already confirmed room. Send it once to the requester after release and confirmation. Direct reflector entry, automatic links, restoration, admin tuning and Info retain their own status messages. Discard a queued confirmation when its request is superseded. Use the station's existing target pronunciation for `{target}` and send the exact slow-data message `Set TO = TALK`, including when speech is unavailable.

> Linked to {target}. To transmit, set your radio's DIRECT INPUT [[ ˈɑːɹ ]] [[ pˈiː ]] [[ tˈiː ]] to TALK - that's the letters [[ tˈiː ]] [[ ˈeɪ ]] [[ ˈɛl ]] [[ kˈeɪ ]] for the outgoing call sign to transmit on the reflector.

**Acceptance checks**

- Capture what the IC-9700 Internal Gateway sends for `TALK` and `RPTTX` in Direct Input (RPT) and (UR). Record the displayed TO, lookup and PTT header. Icom documents a slash and eighth-position node for RPT and a station callsign for UR. Confirm that the spoken RPT instruction works on the front panel before publishing it. A radio that rejects the entry locally gives the gateway no packet to translate. [IC-9700 Advanced Manual, page 11-10](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=125)
- Use two controlled reflector modules and a second listener. Check that neither module receives media from the selecting PTT. Confirm the repeat prompt arrives after release and acceptance, then check byte-for-byte media, CQ addressing and the requested module on the next PTT. Exercise late acceptance, early release, busy, rejection, mute and superseded selections. Check continued service to the other radio. Repeat with a cached route after an alias edit, and with public endpoint verification in progress.
- Compare explicit link, repeat explicit link, direct selection and reconnect. Decode the 20-character slow-data field and listen for R-P-T, T-A-L-K, “TWO” and the last sentence on the receiver. In the gateway test image, Amy rendered and encoded the full REF012 A prompt in 24.78 seconds of audio at default speed and 45.36 seconds at the slowest speed. The explicit-link notice and its WAV preview allow up to 120 seconds. Ordinary status speech retains its 30-second limit. Confirm the RPT menu path on the radio.

## Production gateway proposal for approval · December 4, 2026

**Decision requested.** Start each enrolled radio session unlinked by default. Admins can opt a radio into linking a particular reflector and module at session start. REF012 A is the operator's local reflector and follows the same directory, routing and access rules as every other room. Radios listening to the same module share a compatible upstream connection. Start with D-Plus, qualify the other protocols individually, and keep local echo available throughout. This proposal supersedes the original bench design below.

For example, if two radios are on REF012 A and one unlinks, the other keeps hearing REF012 A. A third radio on XRF757 B can transmit at the same time. If REF012 drops, only its current subscribers receive the loss notice.

### When a radio connects

After accepting a new G3 registration and replying to presence, send one private `INFO` transmission to the enrolled radio's validated DV endpoint, as soon as it can receive. The default greeting is **“Gateway connection established. Link a reflector to begin communicating.”** Display `GATEWAY CONNECTED`. The operator can hear the welcome before touching PTT. Repeat presence packets refresh the existing session silently. Keep the welcome scoped to that radio and session, defer while it is keyed, and discard queued guidance if its link state changes.

Under **Admin → Users & radios → Session start**, offer **Start unlinked** (default) and **Link to reflector…** with a directory entry and module. A gateway-wide default may be inherited or overridden per radio. For automatic linking, greet with **“Gateway connection established.”** and start one link attempt on registration. Use the usual private confirmation after acceptance, or report the actual failure and leave the radio unlinked. Operator commands take precedence over a pending startup attempt. An explicit unlink holds for the rest of the session, including presence refreshes. Apply the configured start policy again only on a genuinely new session. The last room used and the bare-`L` shortcut are separate from the session-start setting.

### What happens when an operator keys up

| Radio TO | Proposed action |
|---|---|
| Slash followed by a directory name and module, e.g. `/XRF757B` | On first selection or a change of target, key briefly and release to link. Consume that PTT locally. Once linked, leave TO there and use subsequent PTTs for voice, pictures or text. Accept the corresponding padded repeater form, as seen in the bench capture. |
| Explicit link, e.g. `XRF757BL`, or seven spaces and `L` | Link to the specified room or to an admin-configured manual link shortcut. A bare `L` with no shortcut gets local guidance to select a reflector. Repeating an already satisfied link request returns status. |
| Seven spaces and `U`, `I` or `E` | Unlink this radio, answer Repeater Information, or echo this PTT locally. All three work on the first key-up, even while unlinked. |
| First ordinary PTT while unlinked | On release say **“System not linked. Link to a reflector to begin communicating.”** Display `NOT LINKED`. This applies to any received non-command PTT, including an unsupported direct call or ordinary Gateway CQ. Keep its entire transmission local. The welcome and this first guidance have independent delivery records so hearing the welcome never suppresses the first-PTT reply. Later ordinary PTTs while unlinked may repeat the guidance subject to cooldown. |
| Ordinary PTT on an established link | `HOTSPOT` or a received `CQCQCQ` talks on this radio's confirmed selection. Unsupported personal calls or ordinary Gateway CQ receive the specific local explanation. Keep the fixed `HOTSPOT` memory because the 9700 can suppress ordinary CQ in Terminal Mode. The gateway can respond only to PTTs that reach it. |
| Recognizable link request with an unknown or invalid target | Return the specific link error locally. Explicit commands take precedence over ordinary unlinked guidance. |

**Bench-to-live change.** Retire the bench-only echo alias `/REF012A` when live routing is enabled. Local echo then uses the explicit `E` command on every radio. Pilot with an operator-selected room after proving explicit echo and telling the operator about the change. A cached route from the bench grants no permission to transmit. Only a newly confirmed selection, manual or automatic, enables media for that room.

A G3 lookup may be repeated, speculative or cached. Return a route tied to this terminal and destination. Commit the operation once, on a validated PTT and EOT. Handle missing EOT by ending the stream without executing an incomplete command. If the radio permits local diagnostic routing for an unknown target, return only that private route. An immediate G3 negative response can prevent the radio sending any DV at all; surface that case in the UI. An unknown, busy or failed selection never sends the attempted PTT into the previous room. The proposed default detaches this radio from its old room when it commits a change. An admin retune uses the same state machine. Pin a current transmission to its admitted room and stream generation, then process a normal retune at idle.

### Radio sessions, shared reflector links and media

```mermaid
flowchart LR
  R["Terminal Mode radios"] <-->|"G3 over UDP"| G["Gateway · radio sessions"]
  G <--> M["Module subscriptions and active talkers"]
  M <--> F["D-Plus / DExtra / DCS adapters"]
  F <--> U["Reflectors"]
  A["Admin browser"] <-->|"HTTPS"| W["Admin web service"]
  W <-->|"Local control socket"| G
  G --> Q["Batched event writer"]
  Q --> DB[("PostgreSQL")]
  W <--> DB
```

- **Identify radios before routing.** Keep the existing three G3 UDP listeners. Track the registered station, owner, terminal identifier, observed control endpoint, validated DV endpoint, registration generation and last observed time. Separately retain the transmitting MYCALL and MY2 and the enrolled operator/device relationship. Control replies go to the request's source port. Downlink DV uses the verified radio endpoint, initially its unique IPv4 address on port 40000. A radio callsign on UDP is a claim. Enroll a station and its allowed callsign/address bindings on a trusted LAN or a per-site VPN. Reject an ambiguous duplicate or address move pending re-enrollment. Two radios behind a common NAT need distinct routable addresses until a supported multiplexing scheme is demonstrated. Separate the Windows/WSL station firewall enrollment from the web user's permissions. [XLXD G3 implementation](https://github.com/LX3JL/xlxd/blob/master/src/cg3protocol.cpp)
- **Keep three kinds of state.** Each radio owns its desired target, effective subscription, cached routes and private announcements. Each logical reflector/module owns its subscribers and one active talker in either direction. Each compatible upstream connection owns the socket, gateway identity, handshake, last valid activity and retry generation. Unlinking one subscriber leaves its neighbors on air. Release an unused connection after a short grace period. Different modules can carry simultaneous conversations where the peer supports them.
- **Share upstream logins deliberately.** Use the station's authorized gateway callsign/module for login and routing. Preserve the originating MYCALL/MY2 in the outbound DV header, map RPT fields per adapter, recalculate checksums where required and rewrite UR to `CQCQCQ  `. Key sharing by logical target, protocol, validated endpoint and upstream identity. Two directory names can share an IP and still designate different services. Qualify simultaneous subscriptions per peer. If its session or callsign limit prevents another link, return a capacity error to that requester.
- **Forward each admitted stream once.** Validate the peer, header fields, CRC where present, module and admission policy. Key streams by source session, leg, generation and wire stream ID. Preserve all 12 DV payload bytes and normal end framing across transports, including Fast Data. Pace at 20 ms using a monotonic clock, with bounded reorder and duplicate suppression. Fan out to eligible local subscribers once, excluding the sender. Suppress reflected copies even if the peer rewrites stream IDs. Different rooms never feed one another. A competing PTT gets a busy indication on release. Expire a lost EOT, drop aged queues, and protect other listeners from a slow endpoint.
- **Keep control work off the frame clock.** The media worker owns the sockets and stream state. The private control socket accepts authenticated, scoped operations from the admin service. Put synthesis, disk writes, directory fetches and analytics off the media loop. Use one scheduler for due egress slots with bounded per-radio queues. Cache generated audio by template, target, voice and settings revision. Link control continues to work if speech synthesis fails.

| Reflector family | Handshake and evidence required |
|---|---|
| REF / D-Plus, UDP 20001 | Connect, log in, require `OKRW`. Login covers the reflector. Select and filter the module locally using DV headers. Show host acceptance and last observed module traffic separately. Reject unassignable headerless traffic. |
| XRF / DExtra, UDP 30001 | Correlate the request, gateway identity, module, endpoint and supported acknowledgement form. Qualify any peer-specific keepalive-based acceptance with fixtures. |
| DCS and XLX / DCS, UDP 30051 | Correlate module-specific replies and polls. Keep XLX as the operator-facing name and use its DCS wire identity. Use a distinct socket for each admitted module-bound session. Reconstruct stream starts from the routing carried with DCS media. |

Port and packet handling already exist in the desktop client. Its *originated* media builder can replace sequence-zero bytes, so forwarded traffic needs a verbatim-payload path. Use the T-Beam captures and codec tests as independent fixtures.

### Link state and operator feedback

Track **unlinked → linking → linked**. An explicit rejection ends the attempt. A peer-sent disconnect records *remote disconnect* and waits for a new operator request by default. Loss of valid polls or a transport failure closes the active subscription and enters *reconnecting* while demand exists. Retry with bounded exponential backoff and jitter. Stop at the retry budget or immediately on unlink, ban, expiry or superseding selection. Ignore late replies using the connection generation. A return to service opens a new credited link interval. An ordinary PTT during linking or recovery stays local and can report that current state. After a gateway restart, obtain a fresh registration and apply the radio's configured session-start policy.

Use one event catalog in the setup file. Each event has an enabled flag, spoken template, display template, priority and repeat cooldown. Speak the target with the existing pronunciation settings, for example “Linked to R E F zero one two Alpha.” Reserve “disconnected us” for an explicit peer message. A silent timeout can establish only that the gateway lost contact. If a control packet is ambiguous, use the neutral loss message and retain the evidence in the event log. Both templates use the radio's actual target. The table shows sample 20-character display output for the local reflector.

| Event | Private voice | Radio display |
|---|---|---|
| New session, start unlinked | Gateway connection established. Link a reflector to begin communicating. | `GATEWAY CONNECTED` |
| New session, automatic link configured | Gateway connection established. | `GATEWAY CONNECTED` |
| Linking takes longer than the short notification delay | Linking to {target}. | `LINKING REF012 A` |
| Link accepted | Linked to {target}. | `LINKED REF012 A` |
| Explicit unlink | Reflector unlinked. | `REFLECTOR UNLINKED` |
| Ordinary PTT while unlinked | System not linked. Link to a reflector to begin communicating. | `NOT LINKED` |
| Repeater Information, unlinked / linked | D-Star terminal gateway. No reflector linked. / D-Star terminal gateway. Linked to {target}. | `NOT LINKED` / `LINKED REF012 A` |
| Repeater Information, linking / reconnecting | D-Star terminal gateway. Linking to {target}. / D-Star terminal gateway. Reconnecting to {target}. | `LINKING REF012 A` / `RETRYING REF012 A` |
| Unknown target / explicit rejection | Unknown reflector. / Link refused by {target}. | `UNKNOWN REFLECTOR` / `LINK REFUSED` |
| No handshake reply | Unable to link. No reply from {target}. | `NO REPLY REF012 A` |
| Explicit peer disconnect | {target} disconnected us. | `DROPPED BY REF012 A` |
| Lost keepalive / network error | Lost connection to {target}. Retrying. | `LINK LOST REF012 A` |
| Reconnected / retries exhausted | Reconnected to {target}. / Still offline. Key the link command to retry. | `RESTORED REF012 A` / `OFFLINE REF012 A` |
| Busy / capacity / TX time limit | Module busy. / Gateway at capacity. / Transmit time limit. | `MODULE BUSY` / `GATEWAY FULL` / `TX TIME LIMIT` |
| Unsupported individual call / Gateway CQ | Callsign routing is unavailable. / Gateway CQ is unavailable. | `CALLSIGN UNSUPPORTED` / `GATEWAY CQ UNAVAIL` |

**Repeater Information** identifies the service and reports this radio's current state on request. It never changes the selection. Reply once after the command PTT ends, including when it is the first PTT. The bench captured the eight-character information lookup (seven spaces and `I`); verify the named front-panel menu path on the IC-9700. With Piper’s US English Amy medium voice at the default slow pace, the Linux gateway generated a 4.3-second idle reply. The linked, linking and reconnecting replies for REF012 A took 7.8–8.2 seconds of airtime in the same check.

Keep **Repeater Information speech under 15 seconds**. Measure the synthesized audio using the selected voice, speed, pronunciation and actual target. Apply this limit only to the Repeater Information request. If the full version would reach 15 seconds, use a prevalidated short state phrase (e.g. “Gateway linked.”) and put the target on the display. Validate the short variants on settings changes so the message always finishes within the limit.

Deliver status as a separate, private gateway-originated DV transmission using the proven `INFO` header. Encode the 20-character station message as four indexed five-character blocks in the slow-data cycle; pad with spaces and repeat complete cycles. Preview templates using the longest supported substitutions and reject overlength or unsupported characters at save time. Use pre-encoded silence for a display-only message if TTS is disabled or unavailable. Give user traffic priority, send after unkey or at the next idle opportunity, expire stale events, and coalesce a shared outage to one loss and one final outcome per affected radio. An explicit status request always reports current state. Never overwrite user slow data or send gateway announcements upstream. Test both the live display and **RX History → Detail → RX Message** on the IC-9700.  [IC-9700 advanced manual, RX History](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=132)

### Hosts JSON and safe updates

An administrator can import a local `DStar_Hosts.json` at installation. Each row supplies `name`, `reflector_type` and `ipv4` under `reflectors`. There is no module inventory, operating status or TX permission in the feed. Keep non-reflector gateway names searchable as directory information. Accept exact supported reflector names, including alphanumeric suffixes, and a separately validated module. Preserve aliases that share an IP.  [Pi-Star JSON feed](https://www.pistar.uk/downloads/DStar_Hosts.json)

After installation, an administrator updates the directory manually in **Settings**. Upload a local JSON file, preview the added, removed, changed and quarantined hosts, then activate the reviewed version. Validate size, encoding, schema, normalized uniqueness, family and canonical addresses before staging. Check address policy at use and preserve explicit private lab overrides. Store versions by SHA-256, audit activation and atomically replace the active index. A failed import or restart uses the last valid version. Existing sessions retain their resolved endpoint until reconnect or a deliberate admin drain.

### Admin console

Use a separate web service with server-rendered pages, paginated tables and a bounded server-sent event feed for live changes. Each radio, user, room and stream links to its detail view. Start with private management access through localhost or VPN. Put HTTPS and authenticated access in front of remote administration.

| Page | Operator work |
|---|---|
| **Overview & live traffic** | Show registered and last-seen radios, linked radios, upstream connections, active rooms/talkers, directions, durations, protocol, classification and end reasons. Filter or pause the live view. Drill into one incident to see the last valid upstream packet, who was affected, retry state, frame loss and egress delay. |
| **Reflector links** | Show desired and effective room per terminal, logical rooms and their underlying sockets, subscribers and upstream evidence. Tune or unlink one radio, retry a room, or drain a connection. Preview how many users a shared action affects. |
| **Users & radios** | Enroll or disable a device, map callsigns and addresses, and set its session-start behavior or inherit the gateway setting. Show the effective startup room alongside the current room. View sessions, disconnect a terminal, and apply or revoke moderation rules. Show contested identities and shared IPs. |
| **Analytics** | Sort users server-side by TX time, linked time, submitted voice traffic, picture bytes/count and text bytes/count. Filter by period, direction, terminal, callsign, reflector/module and outcome. Drill down to the underlying sessions. Export filtered metadata for authorized staff. |
| **Reflector Hosts** | Search the active directory, page through matches, inspect the last update time and moderate links to a reflector. Administrators manage manual JSON uploads and activation under Settings. |
| **Gateway settings** | Edit gateway callsign/module, allowed networks, session-start default, optional manual link shortcut, protocol profiles, timeouts, limits, speech settings, templates and retention. Preview the rendered voice duration and 20-character display privately. Identify changes that apply immediately, next link, next session or after restart. |
| **Health & audit** | Show CPU/memory, sockets, queue age, missed deadlines, event backlog, dropped metrics, storage, directory age, last backup, active config revision and recent changes. Record actor, reason, time, target, old/new value or revision, scope, and outcome for control actions. |

**Configuration ownership.** Keep operator-editable settings and templates in a versioned `gateway.toml` format. Mount a persistent configuration *directory* so atomic file replacement is visible in Docker. A single configuration writer validates edits from the UI, checks the expected revision, writes atomically and retains the last good file. Validate external editor changes through the same reload path. Show a conflicting edit or rejected revision in the UI. Store enrollment and moderation settings in the station configuration, traffic analytics in PostgreSQL, and administrative actions in the rotating server audit log. Keep credentials in deployment secrets. The admin service has no Docker socket or general shell access. Apply server-side authorization to every action and export, cookie/session protections, CSRF protection and rate limits. Use viewer, operator/moderator and administrator roles with scoped privileges. Prefer OIDC with MFA for shared deployments and a documented local bootstrap/recovery path. [OWASP authentication guidance](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html)

**Starting settings to qualify on hardware.** Use a 15 s handshake deadline and upstream silence timers of 30 s for D-Plus and 60 s for DExtra/DCS as starting points from the listener. Retain the protocol's poll cadence; silence means absence of valid peer traffic, including keepalives. For transient loss propose a 2 s initial retry doubling to 60 s with jitter, stopping after 5 min. Start with a 1.5 s missing-EOT guard for voice, a separately measured data gap timeout, 180 s continuous TX limit, 10 s empty-room grace and an optional 12 h terminal inactivity lease for the pilot. Show a receive-only radio's last observation and lease separately from link health. Tune lease and data deadlines against an idle listening session and the longest supported picture transfer. Expose units, ranges, relationships and per-protocol overrides. Never let a locally transmitted packet certify that the remote endpoint is alive.

### Moderation and accounting

**Hard ban.** Match an operator or terminal callsign, or a source IP/CIDR. Apply the most restrictive matching action across both identity and network rules. Deny registration or further service when the identity is available. Revoke active subscriptions, stop RX, purge queues and terminate any upstream transmission with one valid EOT. A callsign learned only in the DV header is checked before admitting its media. A ban on a shared source address covers every radio seen at that address. Store the original fixed-width callsign and its normalized match key; treat the MY2 label separately. Show the exact callsigns or network range a rule covers.

**Shadow TX mute.** The radio can register, link, unlink, hear traffic and receive normal status. Silently consume its outbound voice, slow data and Fast Data before it can take the module floor or reach any local subscriber or reflector. Send no mute-specific error, voice or display message. A new mute during TX ends the admitted stream promptly, flushes queued media and suppresses further frames. Record suppressed attempts only in restricted moderation metrics. Unmute takes effect on a fresh PTT. The staff UI previews affected users, especially on a shared IP; rules carry actor, reason, start, optional expiry and a reversible history. A hard ban wins over a shadow mute. Apply policy before local fan-out and upstream forwarding, including cached routes and reconnects.

| Sortable metric | Measurement |
|---|---|
| **TX time** | Track attempted keyed duration and upstream-submitted DV airtime separately. For airtime count unique media slots × 20 ms. Exclude control PTTs, repeated headers, EOT, gateway announcements and echo from public TX totals. Local UDP submission is the last directly observed outbound milestone. |
| **Linked time** | Intersect the terminal's enrolled session and subscription with acknowledged upstream availability. End on outage, unlink, lease expiry, ban or shutdown. Exclude reconnect time. Show per-terminal hours and a per-user union across overlapping terminals. Attribute linked time to an identified enrollment; keep shared/unassigned terminal time in its own row. |
| **Voice** | Count voice-mode frames and encoded bytes by direction. Label the airtime as voice-bearing DV; it can include silence and accompanying slow data. |
| **Pictures** | Parse verified picture framing in slow or Fast Data and count distinct application bytes, completed transfers and partial transfers. Use tile/object identity and checksums where available. |
| **Text** | Count confirmed RS-MS application messages and bytes. Count station messages separately, deduplicating repeated 20-character cycles within a stream. Attribute gateway-generated status to the gateway. |
| **Mixed, unknown and delivery** | A call can contain voice plus a picture or text. Keep distinct media-slot and application counters, with unknown/partial coverage visible. Count an admitted uplink once; show local fan-out copies and per-radio RX separately. |

Use a stream summary keyed by a unique event/stream identity, link membership intervals, per-terminal sessions, moderation rules, immutable audit records and hourly/daily rollups. Deduplicate on retry, use indexed time-range and callsign queries against the rollups, monotonic clocks for elapsed time and UTC for persisted timestamps. Checkpoint open intervals and mark uncertain gaps after a crash. Use bounded background batches and a capped local spool during storage outages. Report any telemetry gap explicitly. Keep enforcement available from the last applied policy; on loss of policy freshness deny new TX rather than admitting unknown users. Reject administrative mutations that cannot be durably audited.

Proposed retention is 30 days for detailed session/stream metadata, 12 months for daily rollups and two 2 MiB generations for the server audit log. Restrict IP history and shadow-rule records by role. Production capture is off by default; existing packet hex logs contain recoverable payloads. Make troubleshooting capture targeted, time/size limited, access-controlled and self-expiring. Default analytics stores counts and classifications without message bodies, pictures or audio.

### Delivery, capacity and acceptance

| Gate | Pass condition |
|---|---|
| **1 · Preserve the bench and qualify session start** | Replay the voice, slow-data and picture fixtures. Hear the welcome exactly once on the IC-9700 before any PTT, including repeated presence. From fresh unlinked sessions test ordinary PTT, slash/explicit link, unlink, Repeater Information and echo as the very first action. Check the corresponding voice/display and zero upstream media for that PTT. Verify each Information variant takes under 15 s, including the short fallback at slow settings, and confirm display-only feedback with a failed TTS worker. |
| **2 · One real reflector** | Use a controlled D-Plus peer to exercise ACK, rejection, loss, busy, retry, late reply, unlink and restart. On two radios, verify one starts unlinked while the other auto-links exactly once to its configured module. Exercise failed startup, operator override during linking, and unlink followed by repeated presence. Then use an operator-designated test module and independent receiver to verify caller, CQ rewrite, module, voice, picture and text in both directions. Observe zero upstream media for command, failed-selection and unsupported-call PTTs. |
| **3 · Multiple users and adapters** | Test same-room fan-out, cross-room isolation, duplicate stream IDs, IP conflicts, stale cached routes, floors, link churn and midstream bans/mutes. Require zero suppressed payload at upstream **and** local listener taps. Repeat interoperability and independent-receiver tests for XRF, DCS and XLX, including two modules on one server and duplicate-login refusal. |
| **4 · Admin and recovery** | Exercise roles, malicious/malformed uploads, stale edits, hosts rollback, rule expiry, manual updates and config reload during a call. Compare analytics with known mixed-media fixtures. Restore config, database and directory from backup into a clean Compose project. Simulate DB loss, gateway restart, delayed events and disk-full behavior. |
| **5 · Measure before expanding admission** | Proposed qualification load on a named host: 1,000 registered radios, 500 linked, 20 simultaneous active rooms including one with 200 listeners. Exercise steady traffic, reconnect storms, concurrent analytics and TTS. Run an 8 h soak. On a lossless local fixture require zero cross-delivery, stable memory and bounded queues, mean egress spacing 19–21 ms and p99 scheduler lateness below one 20 ms slot. Record gateway-induced drops, worst gaps, host CPU, datagram rate and bandwidth. Publish measured capacity for that host. |

Fifty DV frames per second per active listener makes a 1,000-listener room roughly 50,000 outbound media datagrams per second before headers and control. Enforce explicit caps on registrations, upstream connections, subscriber fan-out, concurrent talkers, per-source control rate and announcement queues. Test a hot room separately from many idle registrations. Start with one media owner per station in Compose. Measure on Linux as well as WSL before promising unattended service; the current WSL deployment starts at Windows sign-in. If growth warrants additional workers, assign each room a single fenced owner and give incoming radio flows a stable owner. Do not start multiple independent replicas on the same radio ports.

**Proposed approvals.** Accept (1) unlinked session start with a private welcome and first-PTT guidance, an admin opt-in startup room, and explicit link, unlink, information and echo commands, (2) enrolled radios with distinct routable addresses and shared upstream links where supported, (3) private status and receive-preserving shadow TX mute, and (4) D-Plus first, followed by multi-radio qualification and the remaining adapters. The scale figures and retention periods are proposed starting points. The pilot reflector/module and authorized upstream gateway identity are deployment inputs before a live TX test.

## Original single-radio bench design

Run one headless daemon on `192.0.2.10`. The IC-9700 at `192.0.2.20` supplies the microphone, PTT, speaker and AMBE vocoder. The daemon answers the radio's Icom G3 gateway requests over Ethernet and maintains one outbound reflector session. Both directions carry encoded D-STAR Digital Voice (DV) over UDP. The first release serves one radio and one selected reflector module. The first hardware milestone is hearing your own voice come back through the 9700 with the reflector disconnected.

```mermaid
flowchart LR
    R["IC-9700 · 192.0.2.20"] <-->|"G3 control and DV"| G["Icom terminal adapter"]
    G <--> B["DV stream bridge"]
    B <--> A["Reflector client"]
    A <-->|"UDP"| F["Selected reflector and module"]
    UI["Local operator interface"] --> L["Link controller"]
    G -->|"Destination selected on radio"| L
    L --> A
    L --> B
```

## What the operator does

Keep the radio in **Terminal Mode**, with **Internal Gateway (LAN)** selected and **Gateway Repeater (Server IP/Domain)** set to `192.0.2.10`. Set the operator's MY callsign and the radio's Terminal/AP callsign once. To use REF012 module A, choose **TO → Direct Input (UR)**, enter `/REF012A`, press **ENT**, and leave it there to talk and listen. Changing the last character selects another module. The proposed gateway also accepts known XRF, DCS and XLX destinations with the same eight-character layout. The directory and upstream addresses live on the daemon. Each radio needs zero reflector files to start. [IC-9700 gateway settings](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=166) · [IC-9700 direct entry](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=125)

There is an operating precedent. XLX933's operators document a LAN-connected IC-9700 using `/XLX933N` in UR followed by ENT and PTT, and describe leaving a slash destination selected for a QSO. Icom also documents **Direct Input (RPT)** for a slash-prefixed repeater destination with its module in position eight. The extension here is that the local daemon can translate that destination to a different upstream protocol, including D-Plus for REF012. Individual station routing is outside this gateway's service. Reject an unknown destination locally so a typo or a call addressed to a person cannot broadcast on a previously selected module. [XLX933's IC-9700 instructions](https://www.dstar-france.fr/xlx933-compatible-g3/) · [Icom Terminal Mode operation](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=171)

| Way to select a target | Setup and daily use |
|---|---|
| **Direct TO** | Enter eight characters for a new target. The direct-entry field retains its last value for editing. Icom documents recall of up to 20 previously called TO destinations in DR. Confirm that Terminal Mode transmissions populate that history on this firmware. A new target works as soon as the daemon's directory knows it. [Direct entry and TX History](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=124) |
| **Named Your Call Sign favorites** | For regularly used rooms, save the slash target and a short label under **DV/DD Memory → Your Call Sign**. Recall it under **TO → Your Call Sign**. The IC-9700 supports 300 entries with names up to 16 characters. IC-9700 operators have used these memories for slash destinations in Terminal Mode. [Icom memory procedure](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=152) |
| **Named Gateway CQ favorites** | Add a destination repeater record for each favorite, then choose its group and name. Useful for a small permanent list, including names easier to remember than reflector numbers. A destination-only record can use **USE(FROM) = NO** and skip the RF frequency and offset. Front-panel entry works without a computer. [Repeater list fields](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=143) |
| **Bulk repeater list** | For a prepared fleet or a large set of favorites, prepare the CSV with the existing entries, copy it to the SD card, select the repeater-list import, and restart the radio. Each list change has to reach each radio. This is optional provisioning. [Icom repeater-list import](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_AdvancedManual_ENG_1.pdf#page=117) |
| **Web interface** | Browse by name and link immediately for receive-only use. The next PTT with an explicit slash destination selects that exact target. For operators who want the web interface to choose both RX and TX, keep one optional fixed local destination meaning “use the current web selection.” |

## How the slash destination becomes CQ

1. **Resolve the target at the earliest reliable event.** Accept a known reflector and supported module from the registered radio. The display value `/REF012A` may arrive in a G3 lookup as the padded `REF012 A` plus a repeater-route flag. XLXD reads an eight-byte destination and a route-type bit, returns UR/RPT1/RPT2 and a gateway address, and later inspects the DV header's RPT2. Retain the requested target on the radio-facing route and return the daemon's LAN IP. Correlate the DV header with that route even when the radio reuses a cached lookup. Capture both direct-input menu paths before fixing the accepted wire forms. [XLXD route lookup](https://github.com/LX3JL/xlxd/blob/master/src/cg3protocol.cpp#L252-L342) · [XLXD DV header handling](https://github.com/LX3JL/xlxd/blob/master/src/cg3protocol.cpp#L558-L595)
2. **Translate at reflector egress.** For `/REF012A`, select D-Plus host REF012, module A. Send URCALL as the eight-byte field `CQCQCQ  `, RPT2 as `REF012 A` and RPT1 as the configured local station/module per the D-Plus adapter. Preserve MYCALL, MY2 and the 12-byte DV payload. Build the corresponding routing fields for XRF, DCS and XLX. Apply the CQ rewrite on every reflector adapter, including D-Plus. Remote callers hear a normal module CQ. The 9700 can keep displaying the slash target throughout the QSO.
3. **Keep listening after unkey.** Once the upstream accepts the target, keep receiving its module until the operator changes it or unlinks. A repeat PTT to that target is ordinary voice. Scope duplicate lookups, headers and late replies to the current session. A later PTT explicitly addressed to a different target takes precedence over an idle web selection. If the radio sends nothing at ENT, receive-only retuning from the front panel requires a brief PTT. The web link can tune without keying.
4. **Protect the first spoken word.** Begin the upstream handshake on the first reliable route indication. If it completes before the DV header, forward the whole call normally. If audio arrives first, retain the header and first frames within a short, measured time budget. On acceptance within that budget while still keyed, start at frame zero at normal cadence. If the budget expires or the operator unkeys before acceptance, discard that entire pending transmission, show link status and allow a fresh PTT after confirmation. Verify a local radio indication for linking or retry during the bench test. Never send a partial phrase, a delayed key-up after release, or voice to the previous room. A module change within an accepted D-Plus session can update the receive filter and outbound header without logging in again. DExtra and DCS membership includes the module.

## Radio and reflector adapters

| Socket or session | Responsibility |
|---|---|
| Gateway UDP **12346** | Accept terminal presence from the configured radio, record the presented station and terminal identities, and reply to the requester's source endpoint with the gateway's reachable address. Repeated registration refreshes the session. |
| Gateway UDP **12345** | Resolve supported reflector destinations, local echo and the optional web-selected route. Return radio-facing route fields with **192.0.2.10** as the DV address. Reject unknown routes. Keep local echo available offline. |
| Gateway UDP **40000** | Receive DSVT headers, DV and end-of-transmission (EOT). Start downlink testing from **192.0.2.10:40000** to **192.0.2.20:40000**. A control request's source port is a separate endpoint. |
| Outbound reflector client | REF uses D-Plus on **20001**, XRF uses DExtra on **30001**, and DCS and XLX use DCS on **30051** by default. Keep the operator's XLX name and use its corresponding DCS identity on the wire. Resolve hosts from the existing directory and honor configured endpoint overrides. |

The first three rows follow XLXD's interoperable G3 implementation. It handles 56-byte DSVT headers and 27-byte DV/end packets and repeats downlink headers. Treat those as starting fixtures. Measure registration timing, retries, callsign fields and speaker acceptance on this radio. Bind and advertise the LAN address explicitly on the Windows host. Start the management interface on loopback. The same daemon can later run on a Pi or another host with a reachable radio-facing address. [XLXD G3 port definitions](https://github.com/LX3JL/xlxd/blob/master/src/main.h#L147-L152) · [G3 registration and routing](https://github.com/LX3JL/xlxd/blob/master/src/cg3protocol.cpp#L159-L342) · [G3 DV framing](https://github.com/LX3JL/xlxd/blob/master/src/cg3protocol.cpp#L659-L757)

## What crosses the bridge

Use three events internally. **Start** carries the source endpoint and stream ID, flags, MYCALL/MY2, URCALL, RPT1 and RPT2. **Frame** carries the stream key, monotonic arrival time, sequence 0–20 and the original 12 DV bytes. **End** carries the final sequence and reason. In ordinary voice those 12 bytes hold nine AMBE bytes and three slow-data bytes. Treat them as opaque so the gateway also preserves text, sync and data-bearing frames. The radio handles audio coding.

On uplink, bind each stream to its validated target through EOT, map the route and flags for that protocol, recompute the header checksum where applicable and allocate an outgoing stream ID. On downlink, accept only streams attributable to the selected module, preserve the remote caller, and construct the G3 header and EOT accepted by the 9700. Cache the validated header for that stream. DCS carries routing in each DV packet, allowing the adapter to produce a Start before its first Frame. A repeated header refreshes an existing stream. Drop unidentifiable headerless D-Plus traffic until its module is known.

Use one active talker across both directions. The first admitted stream holds the channel through EOT or a bounded inactivity timeout. Discard a competing transmission as a whole. Timestamp packets on arrival, reorder within a small bounded window, remove duplicates and pace egress at 20 ms using a monotonic clock. Release the floor once, including after a lost EOT. Drop stale slots when the sender falls behind and count missing frames. Never replay a backlog at burst speed or invent application data to fill a hole. Track outgoing streams and suppress reflected copies using direction, caller, recent timing and matching payloads. Bound that history so a later legitimate call from the same operator passes.

## Implementation and recovery

Start with **Python and asyncio** for a single portable process. Bring the relevant pure packet codecs, directory reader and test vectors into the gateway package so installation is independent of the two development checkouts. Reuse the desktop client's parsing and serialization where the semantics match. Its transmit helpers build a new CQ header and substitute sync bytes at sequence zero. Give forwarded frames a verbatim payload path. The T-Beam's bit reversal belongs at its RF hardware boundary. Use its packet fixtures, command grammar and reorder tests to check the new adapters.

One link controller owns the desired target, active session and retries. Web actions and radio destination selections use the same controller. An identical request is idempotent. A change during an admitted call returns busy. On a target change, flush old streams and close the upstream session if the new target requires a fresh handshake. For D-Plus, distinguish the connect reply, login and `OKRW` acceptance. Login is reflector-wide, so filter incoming headers by module. Give DExtra and DCS their own reply correlation, polls and timeouts. Back off after transport loss, expose rejections, and cancel retries on unlink. Persist the last accepted target for startup monitoring and clear that preference on explicit unlink.

The status screen should answer four questions independently. **When did the radio last register or request a route? Which reflector accepted the link? Who is talking in which direction? Where did frames stop?** Show last route or rejection, negotiated target/module, last caller, per-leg received/sent counts, sequence gaps, duplicates, queue age and EOT reason. An idle radio may be silent for a long time. Show its last observation time. Keep disk writes, browser responses and optional bounded packet captures off the timed forwarding path.

## Build order and acceptance

**Passed on December 3, 2026 — IC-9700 Terminal Mode local echo.** Using `/REF012A` over the LAN, the operator confirmed smooth voice playback and that the radio displayed the echoed picture intact. Two voice captures returned all 209 and 384 frames respectively, with identical payloads in order and mean send intervals of 20.00 ms and 20.01 ms. Receive before the first PTT remains a separate bench check.

| Stage | Evidence required to pass |
|---|---|
| 1. Characterize the LAN exchange | On `192.0.2.10`, capture `udp && ip.addr == 192.0.2.20` with a local presence/route responder. Enter `/REF012A` using UR, pause after ENT, key once, unkey and key again. Change only the module and repeat via RPT and TX History. Compare lookup timing/type, eight-byte destination, cached repeats and DV UR/RPT1/RPT2. Record the firmware version and save fixtures. |
| 2. Prove local two-way DV | With upstream disconnected, record a short PTT to local echo. After unkey, return it as a fresh inbound G3 stream. Hear the complete phrase, see the configured echo caller, and see RX release. Then inject a known inbound call after fresh registration **before the first PTT** to establish whether the radio can receive immediately after startup. |
| 3. Bridge one REF module | Use a local D-Plus peer for `/REF012A`, then a designated test module and an independent receiver. Inspect the outbound CQ, RPT2, caller and suffix. Hear the first word with a warm link and a fast cold link. Delay the ACK past the budget and verify zero voice reaches either module from that PTT. Verify receive after unkey, intact slow data, clean EOT and suppression of echoes. |
| 4. Exercise failures and add families | Replay repeated headers, sequence wrap, reorder, loss, missing EOT, busy PTT, reflector restart, radio re-registration and unlink during retry. Verify recovery on the next call. Run the same two-way and wrong-module tests for XRF, DCS and XLX-over-DCS. Measure queue age and output cadence with the status page open. |
| 5. Qualify operator controls and data | Try an unknown target and a personal callsign and confirm zero traffic on the old module. Change the web selection, then key the previous slash destination and verify the final selection and actual receiver agree. Confirm a saved favorite, typed target and recalled target can converge on the same route. Compare DV payloads on lossless replay and use the known-picture fixture for Fast Data. |

Two regressions belong in the first test suite. The T-Beam's good and bad reflector headers both pass CRC, but the bad sample carries different flags and puts the reflector in both repeater fields. Assert the route fields themselves. In the listener's REF012 picture test, an independent receiver recovered all 1,676 DV payloads in order even though REF012 changed the stream ID. Use payload comparison and an independent endpoint as acceptance evidence. The remaining hardware question is which G3 downlink header and startup sequence this IC-9700 accepts. Stages 1 and 2 isolate that question before reflector behavior enters the test.
