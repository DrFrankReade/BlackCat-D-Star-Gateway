# Black Cat D-Star Gateway

Black Cat connects Icom Terminal Mode radios to D-STAR reflectors and provides a local web console for station operators.

## Configure a fresh checkout

Copy `.env.example` to `.env`. Set `GATEWAY_IP` to the host's LAN address and `RADIO_IP` to the enrolled radio's address. Set `DSTAR_CALLSIGN`, `DSTAR_TERMINAL` and `DSTAR_OPERATOR` to your station and radio identities before the first start. After initialization you can edit identities in **Admin → Settings**. The addresses and callsigns shown below are examples.

The included directory resolves the optional private reflector. To seed a new station with public reflectors, download the directory from [Pi-Star](https://www.pistar.uk/downloads/DStar_Hosts.json), save it locally as `DStar_Hosts.json` and set `DSTAR_HOSTS_FILE=./DStar_Hosts.json` in `.env`. On an existing station, import and activate the directory in **Admin → Settings**.

## Operate the multi-radio gateway

Open [station administration](http://127.0.0.1:8073/) on the Windows host. Sign in as `admin` with the token displayed by the command below. Roles `operator` and `viewer` have separate token files. For remote access use an SSH tunnel or an HTTPS identity proxy on the gateway host.

```sh
cd ~/src/BlackCat-D-Star-Gateway
sudo docker compose exec gateway cat /state/admin.token
sudo docker compose ps
```

On the gateway PC, PowerShell can display the same admin password locally:

```powershell
wsl -d Ubuntu -u root -- docker exec dstar_tcpterm-gateway-1 cat /state/admin.token
```

Loopback refers to the gateway PC. To use the panel on a second LAN computer when SSH is available on the gateway host, run `ssh -N -L 18073:127.0.0.1:8073 USER@192.0.2.10` there and open `http://127.0.0.1:18073/`.

Re-enter Terminal Mode to register and hear the welcome. By default, use an explicit link command to select a reflector. Seven spaces followed by `I`, `U` or `E` requests information, unlinks, or echoes locally.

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
sudo docker compose build gateway
sudo docker compose run --rm dev
sudo docker compose up -d --no-build --wait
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


### Pilot verification

The December 4 pilot received a D-Plus `OKRW` login response at REF012 and disconnected after the control exchange. Public media TX stayed disabled. The isolated radio simulator received the welcome (4.42 s) and unlinked Repeater Information (3.36 s) with their display text. The Docker build runs 12 regression tests, including local dual-radio fan-out, picture and text accounting, mute during TX, module-specific acknowledgements, and incoming media on all three transports.

Run `sudo docker compose run --rm --no-deps dev python qualify.py --seconds 30` for the 500-listener, 20-room loopback test. Use `--listeners 1000` to exercise a single busy room. Both 30-second runs delivered every expected media datagram on this WSL host. The hot-room run measured 2 ms p99 scheduler lateness. These measurements exercise UDP fan-out; the physical speaker/display, independent public receiver and other reflector operators' connection policies require separate field checks.

## Original bench reference

The instructions below describe the earlier single-radio echo harness. To run that instead, use `sudo docker compose -f compose.yaml -f compose.bench.yaml up -d --wait gateway`. Use the base Compose file to switch back to the station.

This gateway runs in a Linux container. It answers G3 presence and route requests from one configured radio and records the UDP exchange. The current bench destination `/REF012A` echoes voice and pictures locally after PTT release. Public reflector transport is still pending. See [the gateway design](ARCHITECTURE.md).

## Administer and develop in WSL

From PowerShell, run the following command in the checkout to open it in Ubuntu.

```powershell
wsl -d Ubuntu --cd .
```

The container uses the code in its built image and reads the host's [gateway.toml](gateway.toml). The following commands run in Ubuntu. Use your Ubuntu user's password if `sudo` prompts. Development and container health checks work in staging. Use the deploy, resume and host HTTP commands once Docker owns the radio ports.

| Task | Command |
|---|---|
| Check container health | `sudo docker compose ps` |
| Check the last registration, route, playback and timing | `curl -fsS http://127.0.0.1:8073/status` |
| Watch packet and gateway events | `sudo docker compose exec gateway tail -n 5 -F /app/logs/packets.jsonl` |
| Check startup errors | `sudo docker compose logs --tail=50 gateway` |
| Run tests against the working tree | `sudo docker compose run --rm dev` |
| Open a development shell with the same Python, codec and voices | `sudo docker compose run --rm dev sh` |
| Deploy edited Python or dependencies | `sudo docker compose up -d --build --wait gateway` |
| Stop or resume the radio service | `sudo docker compose stop gateway` or `sudo docker compose up -d --wait gateway` |

The dev container mounts the checkout at `/workspace` and has only loopback networking. Its radio simulations can run during a real transmission. It runs as UID/GID 1000 by default. To use a different Linux file owner, pass `sudo env DEV_UID=$(id -u) DEV_GID=$(id -g) docker compose run --rm dev sh`.

New captures live in the Docker volume `dstar_tcpterm_captures` across image rebuilds. Earlier Windows captures are in the project's `logs/` directory. The selected echo link and counters start fresh each time the daemon starts. To select the local link again, key `REF012AL`.

On this station a limited Windows task starts Ubuntu at user sign-in and holds it open after the terminal closes. Systemd starts Docker, and Docker's `unless-stopped` policy brings back the last deployed gateway. In PowerShell, run `.\scripts\wsl-keepalive.ps1 Status` to check the task and keeper, `Install` to install or repair them, or `Remove` to remove the launcher. A deliberate `wsl --shutdown` or sign-out interrupts the service. Run `Install` after a manual shutdown to resume it immediately. [WSL systemd lifecycle](https://devblogs.microsoft.com/commandline/systemd-support-is-now-available-in-wsl/)

### Staging alongside the Windows daemon

Run `sudo docker compose -f compose.yaml -f compose.staging.yaml up -d --wait gateway` to exercise the service with its production image, config and capture volume in an isolated network namespace. While staged, the Windows endpoint on TCP 8073 still belongs to the native gateway. Read the container's own status from Ubuntu with this command.

```sh
sudo docker compose exec -T gateway python -c 'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:8073/status").read().decode())'
```

On this station, install the IC-9700 firewall rule in the setup section below, then run the following from the project in PowerShell. The first command checks the station. The second hands the ports to Docker. Then re-enter Terminal Mode and send a short `/REF012A` echo to verify the speaker.

```powershell
.\scripts\switch-to-docker.ps1 -GatewayAddress 192.0.2.10 -RadioAddress 192.0.2.20 -CheckOnly
.\scripts\switch-to-docker.ps1 -GatewayAddress 192.0.2.10 -RadioAddress 192.0.2.20
```

## Spoken status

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

Save the file and key again. The daemon reloads edited settings at the next idle lookup or PTT header. A parsing error leaves the previous settings active and appears as `config_error` in status. Compose mounts the file read-only from the host. If an editor replaces the bind-mounted file and the container still sees the old version, use `docker compose up -d --force-recreate gateway`.

The Linux gateway uses Piper’s US English Amy medium voice for notices, admin announcements and WAV previews. The default `speed = 1.0` gives Amy a slow radio cadence at 80% of her normal rate. Lower values slow her further. The gateway synthesizes offline, converts the audio to 8 kHz mono PCM and caches the last 64 encoded phrases. Ordinary voice and picture echoes use the radio's original DV payloads. [Amy model](https://huggingface.co/rhasspy/piper-voices/tree/v1.0.0/en/en_US/amy/medium) · [D-STAR encoder](https://github.com/arancormonk/mbelib-neo/releases/tag/v2.6.15)

## Try the radio

1. Start the harness on the computer with IPv4 address `192.0.2.10`. The defaults accept the IC-9700 at `192.0.2.20`. Open [local status](http://127.0.0.1:8073/status) on the host.
2. On the radio, select Internal Gateway (LAN), point Gateway Repeater at the host, and enter Terminal Mode. If the radio was already in Terminal Mode before startup, exit and re-enter it to elicit fresh presence traffic. A `registered` event shows that the daemon received the terminal identity.
3. Select **TO → Direct Input (UR)**, enter `/REF012A` and press **ENT**. Pause briefly to distinguish entry from PTT in the trace. Speak a two-second phrase and unkey. The harness accepts the padded repeater form too. If UR yields no usable route, repeat using **Direct Input (RPT)**.
4. Watch for `lookup`, `header`, `echo_start` and `echo_end`. Listen for the full phrase, check the displayed caller/suffix and confirm that RX releases. A second PTT tests route caching. The echo uses the original sender with suffix `ECHO`, a fresh stream ID, a 450 ms turnaround and 20 ms frame pacing. The incoming EOT triggers playback. A missing EOT or a recording exceeding 1,500 frames discards the recording.

Each line of `logs/packets.jsonl` carries a UTC timestamp and event. Raw RX/TX events include the endpoint and hex payload. The log rotates at 8 MB and keeps three older files. The status endpoint reports counters since startup and the most recent event of each type. An `echo_end` means the packets were submitted to UDP. Hearing the speaker is the hardware acceptance check. If status shows only `ready` after re-entry, verify the gateway address and the host's inbound UDP rules. If a header is recorded but no echo starts, check the route, stream ID and EOT in the trace.

## Native run

For spoken announcements on a Windows host, run the gateway in the WSL container as described above. For a native echo-only bench, set `enabled = false` under `[speech]` in a copy of the configuration, then start the harness with 64-bit Python 3.11+.

```powershell
python -u harness.py --config .\echo-only.toml
```

The tests use temporary loopback UDP ports. They exercise presence, accepted and rejected routes, repeated headers, sequence rollover, payload preservation and the echoed end frame. They can run while the bench instance is listening. For another LAN, pass `--bind`, `--advertise` and `--radio`. The advertised address must be reachable from the radio. Stop a foreground run with Ctrl+C. For a detached Windows run, the status JSON includes its PID. After checking it belongs to the harness, stop that PID with PowerShell's `Stop-Process -Id`.

## Set up another Linux or WSL host

The multi-stage Dockerfile builds the D-STAR codec for the container CPU and verifies the Amy model checksum. The runtime image includes Piper, Amy, the model card and the codec license files. The unprivileged service user synthesizes and encodes speech during the build’s loopback test. Speech runs offline without a sound device.

Install Docker Engine with Compose v2 and Buildx on a Linux host that can receive the radio's UDP traffic. On Ubuntu 26.04 with systemd, the distro packages are `docker.io`, `docker-compose-v2` and `docker-buildx`. Enable the engine with `sudo systemctl enable --now docker`. Build and test first, then stop any previous gateway that owns the radio ports before starting the service.

```sh
sudo docker compose build gateway
sudo docker compose run --rm dev
sudo docker compose up -d --wait gateway
curl http://127.0.0.1:8073/status
```

Compose uses Linux host networking to retain the radio's source address and the gateway's UDP source port. The defaults are `GATEWAY_IP=192.0.2.10` (advertised to the radio and used for UDP bind) and `RADIO_IP=192.0.2.20` (the allowed radio). For a different LAN, put the two settings in a `.env` file alongside `compose.yaml`. If necessary, `GATEWAY_BIND_IP` overrides just the UDP bind address. The process binds UDP 12346 for presence, 12345 for routing and 40000 for voice and data. HTTP status defaults to loopback TCP 8073.

On a Windows 11 WSL host, set `networkingMode=mirrored` in the `[wsl2]` section of `%UserProfile%\.wslconfig`. The setting applies to the WSL VM. After restarting WSL, check `wslinfo --networking-mode` and `ip -4 addr` in Ubuntu. The gateway address must appear on a Linux interface. Create the radio-specific rule from elevated PowerShell, substituting both LAN addresses for a different station. [Microsoft's WSL networking guide](https://learn.microsoft.com/en-us/windows/wsl/networking#mirrored-mode-networking)

```powershell
New-NetFirewallHyperVRule -Name DstarTerminalGateway-WSL-IC9700 `
  -DisplayName 'D-STAR Terminal Mode gateway (IC-9700)' `
  -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' `
  -Direction Inbound -Action Allow -Protocol UDP `
  -LocalAddresses 192.0.2.10 -RemoteAddresses 192.0.2.20 -LocalPorts 12345,12346,40000
```

To return the station to the Windows bench, first run `sudo docker compose stop gateway` in Ubuntu. Then use the native run instructions above and re-enter Terminal Mode on the radio.

The proposed on-wire exchange follows the [XLXD G3 reference implementation](https://github.com/LX3JL/xlxd/blob/master/src/cg3protocol.cpp). The bench trace and speaker test establish which routing fields this IC-9700 actually accepts.
