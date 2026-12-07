# Black Cat D-Star Gateway

Black Cat connects Icom Terminal Mode radios to D-STAR reflectors over IP. Each radio can select a reflector and module. A local web console lets the station operator manage links, control who can transmit, and review activity.

## Configure a fresh checkout

Use a host with Docker Engine, Compose v2, and Buildx that can receive UDP traffic from your radio. The default deployment uses Linux host networking. Allow UDP ports 12346 for registration, 12345 for route lookups, and 40000 for voice and data.

1. Copy `.env.example` to `.env` in the project directory.
2. Set `GATEWAY_IP` to the server address the radio can reach and `RADIO_IP` to the enrolled radio's address.
3. Set `DSTAR_CALLSIGN` to the gateway's callsign, `DSTAR_TERMINAL` to the radio's Terminal/AP callsign (including its module letter), and `DSTAR_OPERATOR` to the operator's callsign.
4. To use public reflectors, save a compatible directory as `DStar_Hosts.json` and set `DSTAR_HOSTS_FILE=./DStar_Hosts.json` in `.env`. The bundled example contains only the optional private reflector. You can also import a directory later in **Admin → Settings**. [Pi-Star reflector directory](https://www.pistar.uk/downloads/DStar_Hosts.json)

Build and start the gateway from the project directory, then check that the services are healthy.

```sh
docker compose up -d --build --wait
docker compose ps
```

## Operate the multi-radio gateway

Open the [admin console](http://localhost:8073/) on the gateway host. Sign in as `admin` using the token printed by this command.

```sh
docker compose exec gateway cat /state/admin.token
```

On the IC-9700, select **Internal Gateway (LAN)**, set **Gateway Repeater (Server IP/Domain)** to your `GATEWAY_IP`, and enter Terminal Mode. Check **Admin → Radios** for the registration. To test the audio path before connecting to a reflector, set **TO** to seven spaces followed by `E`, speak briefly, and release PTT. The gateway plays your audio back.

| To do this | On the radio |
|---|---|
| Link to a reflector | Set **TO** to a link command such as `REF030CL` for REF030 module C. Key once and release. |
| Talk on the linked module | After the radio displays **Set TO = TALK**, enter `TALK` as **TO** and press **ENT**. Leave it selected for subsequent transmissions. |
| Hear link status | Set **TO** to seven spaces followed by `I`, then key and release. |
| Unlink | Set **TO** to seven spaces followed by `U`, then key and release. |

New stations start with client transmission to reflectors disabled. Select **Enable client transmission to reflectors** in **Admin → Settings** when you are ready to send traffic upstream. **Links** shows the active modules and their listeners. **Radios** lets you send a private voice announcement to a connected radio. **Moderation** manages bans and transmit restrictions.

For a radio that keeps the reflector address selected as **TO**, enable **Cowboy Linking** in Settings. Key the desired address once to link, wait for confirmation, then key the same address again to talk.

## Admin console screenshots

These examples use simulated radio sessions and documentation-only network addresses.

### Overview

![Overview showing three demo radios, two reflector links, and recent station activity](docs/screenshots/overview.png)

### Radios

![Radios page showing the demo terminals, their link state, and per-radio controls](docs/screenshots/radios.png)

### Links

![Links page showing the reflector modules and the number of listeners on each](docs/screenshots/links.png)
