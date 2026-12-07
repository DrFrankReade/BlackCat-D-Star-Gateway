# Black Cat D-Star Gateway

Black Cat connects Icom Terminal Mode radios to D-STAR reflectors and provides a local web console for station operators.

## Configure a fresh checkout

The gateway runs in Linux containers. Use Docker Engine with Compose v2 and Buildx on a host reachable from the radio. The default LAN deployment uses host networking and needs UDP ports 12346 (presence), 12345 (routing), and 40000 (voice and data). Permit traffic from the enrolled radio to those ports. If you host the containers on Windows, see the [optional WSL setup](docs/wsl.md).

Copy `.env.example` to `.env`. Set `GATEWAY_IP` to the host's LAN address and `RADIO_IP` to the enrolled radio's address. Set `DSTAR_CALLSIGN`, `DSTAR_TERMINAL` and `DSTAR_OPERATOR` to your station and radio identities before the first start. After initialization you can edit identities in **Admin → Settings**. The addresses and callsigns shown below are examples.

The included directory resolves the optional private reflector. To seed a new station with public reflectors, download the directory from [Pi-Star](https://www.pistar.uk/downloads/DStar_Hosts.json), save it locally as `DStar_Hosts.json` and set `DSTAR_HOSTS_FILE=./DStar_Hosts.json` in `.env`. On an existing station, import and activate the directory in **Admin → Settings**.

From the checkout, build and start the station, then check its health.

```sh
sudo docker compose up -d --build --wait
sudo docker compose ps
```

## Operate the multi-radio gateway

Open the [admin console](http://127.0.0.1:8073/) on the gateway host. Sign in as `admin` with the token from the command below. The `operator` and `viewer` roles have separate token files.

```sh
sudo docker compose exec gateway cat /state/admin.token
```

For remote administration, run `ssh -N -L 18073:127.0.0.1:8073 user@gateway.example.org` on your computer, substituting your SSH login and gateway hostname. With the tunnel open, visit [the forwarded console](http://127.0.0.1:18073/).

On the IC-9700, select **Internal Gateway (LAN)**, set **Gateway Repeater (Server IP/Domain)** to your `GATEWAY_IP`, and enter Terminal Mode to register. By default, use an explicit link command to select a reflector. Seven spaces followed by `I`, `U` or `E` requests information, unlinks, or echoes locally.

To link silently, key `REF012AL` once and release (or `REF030CL` for REF030 C). On confirmation your radio displays **Set TO = TALK**. Enter **TALK** as the outgoing callsign, press **ENT**, and leave it selected to talk on the linked module. You can save it under **Your Call Sign**. The announcement names **Direct Input (RPT)**. On the IC-9700, **Direct Input (UR)** is the documented menu for a plain callsign. Existing `HOTSPOT` memories also work. The gateway sends these calls to the reflector as `CQCQCQ`. [IC-9700 Advanced Manual, direct entry](https://icomuk.co.uk/files/icom/PDF/advancedManuals/IC-9700_ENG_AM_3.pdf#page=125)

Use **Admin → Settings → TALK aliases** to set additional outgoing callsigns. The defaults are `RPTTX` and `REFTX`. Enter comma-separated words of one to eight letters, or clear the field to remove the aliases. Changes take effect on the next PTT for connected radios. The same list is stored under `[station]` as `talk_aliases = ["RPTTX", "REFTX"]`. On the IC-9700, Direct Input (RPT) may send `TALK   A`. The gateway answers with the requested repeater name and uses the radio’s currently linked reflector module for voice. RPT has seven columns for the name and one for the node letter. Direct Input (UR) supports all eight columns for the name.

Enable **Cowboy Linking** in **Admin → Settings** to select a reflector by keying its address in **TO**. For example, `REF030 C`, `REF030C`, and `/REF030C` all select REF030 module C. If the radio is unlinked or on another module, the gateway uses that entire PTT to link. After you release PTT and the link is confirmed, your radio says “Linked to REF030 C - Please repeat your last transmission.” Leave **TO** selected and key again to talk. A PTT addressed to the already-linked module carries traffic normally. The station setting is `cowboy_linking` and defaults to `false`.

Key an ordinary call while unlinked for guidance. Only Repeater Information TTS has a 15-second limit. A long room name can remain on the 20-character display when speech uses a shorter fallback.

| Page | Operation |
|---|---|
| Overview | Watch active sessions and recent events. Choose 10, 25, 50 or 100 entries and pause or resume the event feed. |
| Radios | See active and enrolled radios, their operator, connection state and observed addresses. Use a connected radio’s row menu to send a private voice announcement, kick the radio, inhibit transmit or apply a ban. |
| Links | See reflector modules, link state and listener counts. Use the row menu to disconnect a module or block a reflector. |
| Reflector Hosts | Search the active host directory by name, family or address and page through matches. The timestamp shows when the active file was last changed. |
| Settings | Use the client transmission checkbox to enable or disable radio transmissions to all reflectors. Saving takes effect immediately. New stations start with client transmission disabled. You can also manage the reflector host file, edit the active TOML, restore a settings revision or preview speech as WAV. |
| Moderation | Review and revoke bans, transmit inhibits and reflector blocks. Set a duration or choose Permanent. Apply an internet IP ban from a connected radio’s row menu. |
| Analytics | Select a period for the session log or callsign totals. Click a column heading to toggle its sort order and scroll for earlier or later entries. Filter the log by callsign, reflector or activity and export the results as CSV. |
| Health | Inspect gateway telemetry, system memory used and total, and five-minute load normalized by logical CPU count. Load can exceed 100% when work queues up. |

In **Settings → Voice and Display Defaults**, select an event such as `cowboy_link` to edit its speech and radio display, restore either factory default, or preview the saved message as WAV. Use `{target}` in speech for the pronounced reflector and module, and `{room}` on the display for the compact name (for example, `REF030 C`). The display fits 20 characters after substitution. Settings also supports labeled timestamped revisions and TOML download and restore. Analytics, Moderation, Links and Radios have search and numbered pages. Analytics also offers Continuous scroll in Show entries.

Administrative actions are recorded in `/state/admin-audit.jsonl`. Rotation keeps the current file and one older generation, up to 2 MiB each.

To warn a connected operator, open **Radios → ⋮ → Send voice announcement**, enter up to 120 characters and select **Send announcement**. A listening radio hears the message as soon as the speech is ready. A transmitting radio hears it after PTT release. If the operator keys over the message, it starts again after release. Other listeners keep hearing the reflector. The console accepts one pending announcement per radio and requires a verified voice port for public sessions. **Monitor radio TX Stream** is reserved for future use.

The active file is `/state/gateway.toml` on the station volume. Use `[notices]` event templates for station voice and display text. The project-root TOML seeds new stations and still controls the legacy bench. The bundled directory contains the optional private reflector. Import your local directory in **Settings** to enable public reflector lookups. PostgreSQL listens on a private Unix socket. Protect Docker access and backup files as station administrator credentials.

```sh
sudo sh scripts/backup.sh /path/to/new-private-backup
```

To restore, use a fresh Compose project with the staging override. Start its database, restore the dump on stdin with `pg_restore --exit-on-error -U gateway -d gateway`, and unpack the verified station archive into its station volume as UID 10001 before starting the gateway. Detailed analytics retention is configurable. Daily aggregates expire after a year.

For OIDC behind a local HTTPS proxy, supply `OIDC_ISSUER`, `OIDC_JWKS_URL`, `OIDC_AUDIENCE` and `ADMIN_ORIGIN` to the gateway container. Forward a signed RS256 token containing a `groups` claim with `dstar-admin`, `dstar-operator` or `dstar-viewer`. Configure login and MFA at the identity provider.

### Optional private D-STAR reflector

The gateway can reach **XLXPRV A** on its internal Docker bridge at `172.29.73.2:30051/udp`. The separate xlxd 2.7.0 build enables DExtra, DPlus and DCS with one module. The reflector has no published ports, outbound Internet route, interlinks or directory registration. The Docker host needs the subnet `172.29.73.0/29` available.

```sh
sudo docker compose -f compose.yaml -f compose.reflector.yaml up -d --build --wait reflector
sudo docker compose exec -T gateway python - < private-xlxd/connect.py
```

Run the probe while the private room is idle. It checks the gateway's DCS handshake, disconnects and saves the private host address in the active station settings. To select the room on the radio, key `XLXPRVAL`, or key `/XLXPRVA` with Cowboy Linking enabled. For automatic linking at registration, set the radio’s startup room to `XLXPRV A` under **Radios and Links**. The client transmission checkbox in Settings also controls this room. Older configurations with a `[private_tx]` table use the same system-wide switch.


## Development and testing

Build the gateway image and run its unit tests against the checkout. The development container has loopback networking so the radio simulations stay local.

```sh
sudo docker compose build gateway
sudo docker compose run --rm dev
```

Use `sudo docker compose run --rm dev sh` to open a development shell with the codec and speech model. For a running gateway, `sudo docker compose logs --tail=50 gateway` shows recent service output and `curl -fsS http://127.0.0.1:8073/status` shows station status.

To exercise the scheduler with 500 simulated listeners across 20 rooms, run `sudo docker compose run --rm --no-deps dev python qualify.py --seconds 30`. Add `--listeners 1000` for a single busy room. The [architecture guide](ARCHITECTURE.md) describes the radio adapters, session lifecycle and test suites.

## Single-radio echo bench

The bench harness echoes voice and pictures locally after PTT release. It uses the same UDP ports as the multi-radio gateway. To switch the gateway service to the bench, use the override below. To resume the multi-radio gateway, run `sudo docker compose up -d --wait gateway` with the deployment's usual Compose files.

```sh
sudo docker compose -f compose.yaml -f compose.bench.yaml up -d --wait gateway
```

### Spoken status

Set **TO → Direct Input (UR)**, key briefly and release. A route lookup establishes where the radio can send the call. The gateway acts on the command when the stream ends and returns a separate DV transmission with suffix `INFO`. Repeated lookups alone produce no speech. The status page shows `local_link`, the most recent `announcement` and its `speech_end` timing.

| TO | Bench behavior |
|---|---|
| `REF012AL` | Select the local REF012 A echo endpoint. Announce “Linked to R E F zero one two Alpha. Local echo.” |
| `REF030CL`, `XLX227BL` | Announce that the requested reflector link failed. The previous selection survives a failed attempt. |
| Seven spaces followed by `L`, `U`, `I` or `E` | Select the configured default, unlink, request status or echo audio, respectively. Unlinking an active selection announces “Reflector unlinked.” |
| `HOTSPOT` | Speak “Not linked” on an unlinked PTT. Once the bench echo link is selected this destination echoes the caller. Plain Local CQ can be suppressed by the IC-9700 in Terminal Mode. |
| Individual callsign or Gateway CQ to another repeater | Announce the corresponding unsupported-routing message. |
| `/REF012A` | Direct bench echo remains available for voice and picture tests. |

Edit [gateway.toml](gateway.toml) to tune speech. Under `[messages]`, change `linked` for the introduction and `bench_suffix` for the local echo qualifier. Templates support `{target}` for the spoken reflector and module and `{reason}` for the link failure explanation. Under `[speech]`, `speed` sets the voice rate, `character_gap_ms` spaces individual letters and digits, and `group_gap_ms` separates the introduction, prefix, number and module. Under `[pronunciation]`, edit the spoken names of letters, digits and modules.

Save the file and key again. The daemon reloads edited settings at the next idle lookup or PTT header. A parsing error leaves the previous settings active and appears as `config_error` in status. Compose mounts the file read-only from the host. If an editor replaces the bind-mounted file and the container still sees the old version, recreate the bench with `sudo docker compose -f compose.yaml -f compose.bench.yaml up -d --force-recreate gateway`.

The Linux gateway uses Piper’s US English Amy medium voice for notices, admin announcements and WAV previews. The default `speed = 1.0` gives Amy a slow radio cadence at 80% of her normal rate. Lower values slow her further. The gateway synthesizes offline, converts the audio to 8 kHz mono PCM and caches the last 64 encoded phrases. Ordinary voice and picture echoes use the radio's original DV payloads. [Amy model](https://huggingface.co/rhasspy/piper-voices/tree/v1.0.0/en/en_US/amy/medium) · [D-STAR encoder](https://github.com/arancormonk/mbelib-neo/releases/tag/v2.6.15)

### Try the radio

1. Start the harness on the gateway host with the LAN and radio addresses from your configuration. Open [local status](http://127.0.0.1:8073/status) on the host.
2. On the radio, select Internal Gateway (LAN), point Gateway Repeater at the host, and enter Terminal Mode. If the radio was already in Terminal Mode before startup, exit and re-enter it to elicit fresh presence traffic. A `registered` event shows that the daemon received the terminal identity.
3. Select **TO → Direct Input (UR)**, enter `/REF012A` and press **ENT**. Pause briefly to distinguish entry from PTT in the trace. Speak a two-second phrase and unkey. The harness accepts the padded repeater form too. If UR yields no usable route, repeat using **Direct Input (RPT)**.
4. Watch for `lookup`, `header`, `echo_start` and `echo_end`. Listen for the full phrase, check the displayed caller/suffix and confirm that RX releases. A second PTT tests route caching. The echo uses the original sender with suffix `ECHO`, a fresh stream ID, a 450 ms turnaround and 20 ms frame pacing. The incoming EOT triggers playback. A missing EOT or a recording exceeding 1,500 frames discards the recording.

Each line of `logs/packets.jsonl` carries a UTC timestamp and event. Raw RX/TX events include the endpoint and hex payload. The log rotates at 8 MB and keeps three older files. The status endpoint reports counters since startup and the most recent event of each type. An `echo_end` means the packets were submitted to UDP. Hearing the speaker is the hardware acceptance check. If status shows only `ready` after re-entry, verify the gateway address and the host's inbound UDP rules. If a header is recorded but no echo starts, check the route, stream ID and EOT in the trace.
