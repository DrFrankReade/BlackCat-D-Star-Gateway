# Run from Windows PowerShell as the Windows user who owns the WSL distro.
# Install starts the keeper immediately and at sign-in. Remove releases it.
param(
    [ValidateSet('Install', 'Status', 'Remove')]
    [string] $Action = 'Status',
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9_.-]*$')]
    [string] $Distro = 'Ubuntu'
)
$ErrorActionPreference = 'Stop'
$wsl = (Get-Command wsl.exe).Source
$tag = 'dstar-tcpterm-keepalive'

$user = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$taskName = "DSTAR TCPTerm WSL - $Distro - $($user.User.Value)"
$startup = [Environment]::GetFolderPath('Startup')
$shortcut = Join-Path $startup "DSTAR TCPTerm WSL - $Distro.lnk"
$task = Get-ScheduledTask -TaskPath '\' -TaskName $taskName -ErrorAction SilentlyContinue
$hasShortcut = Test-Path -LiteralPath $shortcut

if ($Action -eq 'Install') {
    & $wsl -d $Distro --exec /bin/true
    if ($LASTEXITCODE -ne 0) { throw "Could not start WSL distro $Distro." }
    $psExe = (Get-Command powershell.exe).Source
    # Use a hidden console for WSL. The persisted action needs no PowerShell script file.
    # flock prevents duplicate sessions when Install is run repeatedly.
    $command = "& '$wsl' -d $Distro --cd '~' --exec /usr/bin/flock -n -E 0 -F .$tag.lock /bin/bash -c 'exec -a $tag /bin/sleep infinity'"
    $arguments = "-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -Command `"$command; exit `$LASTEXITCODE`""
    if ($task -or !$hasShortcut) {
        try {
            $run = New-ScheduledTaskAction -Execute $psExe -Argument $arguments
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user.Name
            $principal = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive -RunLevel Limited
            $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
            $task = Register-ScheduledTask -TaskName $taskName -Action $run -Trigger $trigger -Principal $principal -Settings $settings -Force
        } catch {
            if ($task) { throw }
            Write-Warning "Task registration failed. Using your Windows Startup folder. $($_.Exception.Message)"
        }
    }
    if ($task) { Start-ScheduledTask -InputObject $task }
    else {
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
        $link.TargetPath = $psExe
        $link.Arguments = $arguments
        $link.Description = "Keep $Distro running for the D-STAR Terminal Mode gateway"
        $link.Save()
        Start-Process -FilePath $psExe -ArgumentList $arguments -WindowStyle Hidden
    }
    foreach ($attempt in 1..20) {
        Start-Sleep -Milliseconds 250
        & $wsl -d $Distro --exec /usr/bin/pgrep -fx "$tag infinity" | Out-Null
        if ($LASTEXITCODE -eq 0) {
            Write-Output "Installed and verified the $Distro keeper."
            return
        }
    }
    throw "The sign-in launcher was installed but the $Distro keeper did not start."
}

# Avoid booting a stopped distro when checking status or removing the launcher.
$runningDistros = @(& $wsl --list --running --quiet | ForEach-Object { ($_ -replace "`0", '').Trim() })
if ($LASTEXITCODE -ne 0) { throw 'Could not list running WSL distros.' }
if ($Action -eq 'Status') {
    $holding = $false
    if ($Distro -in $runningDistros) {
        & $wsl -d $Distro --exec /usr/bin/pgrep -fx "$tag infinity" | Out-Null
        $holding = $LASTEXITCODE -eq 0
    }
    [pscustomobject]@{ Distro = $Distro; TaskState = $task.State; StartupShortcut = $hasShortcut; KeeperRunning = $holding }
    return
}

if ($task) {
    if ($task.State -eq 'Running') { Stop-ScheduledTask -InputObject $task }
    Unregister-ScheduledTask -InputObject $task -Confirm:$false
}
if ($hasShortcut) { Remove-Item -LiteralPath $shortcut }
if ($Distro -in $runningDistros) {
    & $wsl -d $Distro --exec /usr/bin/pkill -fx "$tag infinity"
    if ($LASTEXITCODE -gt 1) { throw "Could not release the $Distro keeper." }
}
Write-Output "Removed the $Distro sign-in launcher."
