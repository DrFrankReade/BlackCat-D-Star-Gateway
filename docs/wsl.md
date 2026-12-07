# Hosting the gateway with WSL

Use this guide if Docker Engine runs inside WSL 2 on Windows 11. The PowerShell helpers in this repository target a distribution named `Ubuntu`. Run the gateway's Compose commands from the checkout inside that distribution.

## Make the radio reachable

Set `networkingMode=mirrored` under `[wsl2]` in `%UserProfile%\.wslconfig` and restart WSL. In the distribution, run `wslinfo --networking-mode` and `ip -4 addr`. Confirm that mirrored mode is active and that a Linux interface has the LAN address you set as `GATEWAY_IP`. [Microsoft's WSL networking guide](https://learn.microsoft.com/en-us/windows/wsl/networking#mirrored-mode-networking)

From an elevated PowerShell prompt, allow the three gateway UDP ports from the enrolled radio. Replace the local and remote example addresses with your `GATEWAY_IP` and `RADIO_IP`, respectively.

```powershell
New-NetFirewallHyperVRule -Name DstarTerminalGateway-WSL-IC9700 `
  -DisplayName 'D-STAR Terminal Mode gateway (IC-9700)' `
  -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' `
  -Direction Inbound -Action Allow -Protocol UDP `
  -LocalAddresses 192.0.2.10 -RemoteAddresses 192.0.2.20 -LocalPorts 12345,12346,40000
```

Follow the [gateway setup](../README.md#configure-a-fresh-checkout) to start the service. The [admin console](http://127.0.0.1:8073/) uses loopback.

## Optional sign-in startup

If you want WSL to stay running after its terminal closes, run `.\scripts\wsl-keepalive.ps1 Install` from the checkout in PowerShell. Use `Status` to check it and `Remove` to remove the launcher. The script starts WSL at sign-in. Enable the Docker service in the distribution if you want the deployed containers to resume automatically.

## Switching from the native echo bench

If a native Windows bench already owns the UDP ports, build the Linux gateway image first. To test it while the bench is running, use the staging override inside WSL.

```sh
sudo docker compose -f compose.yaml -f compose.staging.yaml up -d --build --wait gateway
sudo docker compose exec -T gateway python -c 'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:8073/status").status)'
```

The switch helper recognizes the stock `python -u harness.py` invocation. If you started the bench with extra arguments, stop it yourself before switching. With the firewall rule installed, run the commands below from the checkout in PowerShell, using the same two addresses as the rule. The first checks the image, network, firewall and port ownership. The second starts the gateway on those ports. Re-enter Terminal Mode on the radio afterward.

```powershell
.\scripts\switch-to-docker.ps1 -GatewayAddress 192.0.2.10 -RadioAddress 192.0.2.20 -CheckOnly
.\scripts\switch-to-docker.ps1 -GatewayAddress 192.0.2.10 -RadioAddress 192.0.2.20
```

For a native echo-only bench, stop the container gateway, copy `gateway.toml` to `echo-only.toml`, and set `enabled = false` under `[speech]`. Run the harness with 64-bit Python 3.11 or later, substituting your addresses.

```powershell
python -u harness.py --config .\echo-only.toml --bind 192.0.2.10 --advertise 192.0.2.10 --radio 192.0.2.20
```
