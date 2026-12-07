# Run as the Windows user who owns the native gateway and the Ubuntu distro.
[CmdletBinding()]
param(
    [switch] $CheckOnly,
    [ipaddress] $GatewayAddress = '192.0.2.10',
    [ipaddress] $RadioAddress = '192.0.2.20'
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$lan = $GatewayAddress.IPAddressToString
$radio = $RadioAddress.IPAddressToString
$ports = @(12345, 12346, 40000)
$statusUrl = 'http://127.0.0.1:8073/status'
$image = 'dstar-terminal-gateway:local'
$ruleName = 'DstarTerminalGateway-WSL-IC9700'
$wslCreator = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'
$compose = @('docker', 'compose', '-f', 'compose.yaml')

function Invoke-Linux {
    & wsl.exe -d Ubuntu -u root --cd $project --exec @args
    if ($LASTEXITCODE -ne 0) { throw "WSL command failed ($LASTEXITCODE): $args" }
}

function Get-GatewayContainer {
    $id = Invoke-Linux @compose ps --all --quiet gateway
    if ($id) { (Invoke-Linux docker inspect $id | ConvertFrom-Json) | Select-Object -First 1 }
}

function Assert-StationFirewall {
    $rule = Get-NetFirewallHyperVRule -PolicyStore ActiveStore -Name $ruleName -ErrorAction SilentlyContinue
    if (!$rule -or $rule.VMCreatorId -ne $wslCreator -or $rule.Enabled -ne 'True' -or
        $rule.Direction -ne 'Inbound' -or $rule.Action -ne 'Allow' -or
        $rule.Protocol -notin @('UDP', '17') -or
        (@($rule.LocalAddresses) -join ',') -notin @($lan, "$lan/32") -or
        (@($rule.RemoteAddresses) -join ',') -notin @($radio, "$radio/32") -or
        (@($rule.RemotePorts) -join ',') -ne 'Any' -or
        ((@($rule.LocalPorts) | Sort-Object) -join ',') -ne ($ports -join ',')) {
        throw "An enabled, effective inbound Hyper-V UDP rule named $ruleName must allow $radio to $lan on ports $($ports -join ', '). Install the scoped rule from the README in an elevated shell, then rerun this script."
    }
}

function Get-NativeGateway {
    # Enumerate first. Filtered NetTCPIP queries report an empty match as an error.
    $allUdp = @(Get-NetUDPEndpoint -ErrorAction Stop)
    $udp = @($allUdp | Where-Object {
        $_.LocalPort -in $ports -and $_.LocalAddress -in @($lan, "::ffff:$lan", '0.0.0.0', '::')
    } | Sort-Object LocalPort)
    $tcp = @(Get-NetTCPConnection -ErrorAction Stop | Where-Object {
        $_.LocalPort -eq 8073 -and $_.State -in @('Listen', 'Bound') -and
            $_.LocalAddress -in @('127.0.0.1', '::ffff:127.0.0.1', '0.0.0.0', '::')
    })
    if (!$udp.Count -and !$tcp.Count) { return }
    if (($udp.LocalPort -join ',') -ne ($ports -join ',') -or
        @($udp | Where-Object LocalAddress -ne $lan).Count -or
        $tcp.Count -ne 1 -or $tcp[0].LocalAddress -ne '127.0.0.1' -or $tcp[0].State -ne 'Listen' -or
        @($udp | Where-Object { $_.OwningProcess -ne $tcp[0].OwningProcess }).Count) {
        throw 'Windows gateway ports are partially occupied or have unexpected listeners. Leaving their owners running.'
    }
    $status = Invoke-RestMethod -Uri $statusUrl -TimeoutSec 3
    if ($status.pid -ne $tcp[0].OwningProcess -or $status.last.ready.bind -ne $lan -or
        $status.last.ready.advertise -ne $lan -or
        ($status.radio -join ':') -ne "${radio}:40000") { throw 'Unexpected native gateway status.' }
    $nativeId = [int] $status.pid
    $process = Get-Process -Id $nativeId
    # Hold a handle to this process object across checks and the eventual stop.
    $null = $process.Handle
    $details = Get-CimInstance Win32_Process -Filter "ProcessId = $nativeId"
    $owner = Invoke-CimMethod -InputObject $details -MethodName GetOwnerSid
    $userSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($owner.ReturnValue -ne 0 -or $owner.Sid -ne $userSid -or
        $process.ProcessName -ne 'python' -or !$details.ExecutablePath -or
        $details.ExecutablePath -ne $process.Path -or
        $details.CommandLine -notmatch '^\s*(?:"(?<exe>[^"]+)"|(?<exe>\S+))\s+-u\s+(?:"(?<script>[^"]+)"|(?<script>\S+))\s*$') {
        throw 'Cannot confirm the Windows gateway process and its owner.'
    }
    if ($Matches.exe -ne $details.ExecutablePath -or
        $Matches.script -notin @('harness.py', (Join-Path $project 'harness.py'))) {
        throw 'Unexpected native gateway launch command.'
    }
    if (@($allUdp | Where-Object {
        $_.OwningProcess -eq $nativeId -and $_.LocalAddress -eq $lan -and $_.LocalPort -notin $ports
    }).Count) { throw 'The Windows gateway process also owns unexpected station UDP ports.' }
    return $process
}

function Assert-LiveContainer($container) {
    if (!$container -or !$container.State.Running -or $container.HostConfig.NetworkMode -ne 'host' -or
        $container.State.Health.Status -ne 'healthy' -or $container.Config.Image -ne $image -or
        ($container.Config.Cmd -join ' ') -ne $expectedArgs) {
        throw 'The station gateway container is not running the expected healthy host-network configuration.'
    }
}

function Stop-DockerGateway {
    $container = Get-GatewayContainer
    if ($container -and $container.HostConfig.NetworkMode -eq 'host') {
        Invoke-Linux @compose stop gateway | Out-Host
        $container = Get-GatewayContainer
        if ($container -and $container.State.Running) { throw 'Docker still owns the station gateway.' }
    }
}

function Restore-NativeGateway($executable) {
    Stop-DockerGateway
    $restored = Start-Process -FilePath $executable -ArgumentList '-u harness.py' -WorkingDirectory $project -WindowStyle Hidden -PassThru
    foreach ($attempt in 1..30) {
        Start-Sleep -Seconds 1
        if ($restored.HasExited) { throw "Native recovery process exited ($($restored.ExitCode))." }
        try { $status = Invoke-RestMethod -Uri $statusUrl -TimeoutSec 1 } catch { continue }
        if ($status.pid -eq $restored.Id) {
            Write-Host "Windows gateway restored (PID $($restored.Id))."
            return
        }
    }
    throw "Native recovery PID $($restored.Id) did not report ready at $statusUrl."
}

$mutex = [System.Threading.Mutex]::new($false, 'Local\DstarTerminalGatewayCutover')
$locked = $false
try {
    try { $locked = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) { throw 'Another station cutover is in progress.' }
    if ((Invoke-Linux wslinfo --networking-mode) -ne 'mirrored') { throw 'Ubuntu needs mirrored WSL networking.' }
    $interfaces = Invoke-Linux ip -4 -j addr show scope global | ConvertFrom-Json
    if ($lan -notin $interfaces.addr_info.local) { throw "Ubuntu does not own $lan." }
    $null = Invoke-Linux docker image inspect $image
    $settings = Invoke-Linux @compose config --format json | ConvertFrom-Json
    $expectedArgs = "--bind $lan --advertise $lan --radio $radio --status-bind 127.0.0.1"
    if ($settings.services.gateway.network_mode -ne 'host' -or
        $settings.services.gateway.image -ne $image -or
        ($settings.services.gateway.command -join ' ') -ne $expectedArgs) {
        throw 'Compose settings do not match this station.'
    }
    $current = Get-GatewayContainer
    if ($current -and $current.State.Running -and $current.HostConfig.NetworkMode -eq 'host') {
        Assert-LiveContainer $current
        Assert-StationFirewall
        Write-Host 'The Docker gateway is already serving this station.'
        return
    }
    if ($current -and $current.State.Running -and
        ($current.HostConfig.NetworkMode -ne 'none' -or $current.State.Health.Status -ne 'healthy')) {
        throw 'The staged gateway has unexpected networking or health.'
    }
    $native = Get-NativeGateway
    if ($native) {
        $executable = $native.Path
        Write-Host "Verified Windows gateway (PID $($native.Id)), Ubuntu mirrored LAN and the Docker image."
    } else {
        Write-Host 'Windows gateway ports are idle. Verified Ubuntu mirrored LAN and the Docker image.'
    }
    Assert-StationFirewall
    if ($CheckOnly) { Write-Host 'Cutover preflight passed.'; return }

    if ($native) {
        Stop-Process -InputObject $native
        if (!$native.WaitForExit(5000)) { throw 'The Windows gateway is still stopping.' }
    }
    try {
        Invoke-Linux @compose up -d --no-build --wait --wait-timeout 60 gateway | Out-Host
        Assert-LiveContainer (Get-GatewayContainer)
    } catch {
        $failure = $_.Exception.Message
        if ($native) {
            try { Restore-NativeGateway $executable } catch { throw "Docker cutover failed: $failure. Windows recovery failed: $_" }
        } else {
            try { Stop-DockerGateway } catch { throw "Docker cold start failed: $failure. Container cleanup failed: $_" }
        }
        throw "Docker cutover failed: $failure"
    }
    Write-Host "Docker is healthy on $lan. Re-enter Terminal Mode and check $statusUrl for a new registration."
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
