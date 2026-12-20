<#
.SYNOPSIS
    Start IB Gateway through IBC if it is not currently serving its API
    port. Safe to run on a schedule.

.DESCRIPTION
    Written for Windows PowerShell 5.1, which is what a Windows VPS has:
    no ternary, no ?? and no && chaining.

    The gap this closes: the `IB Gateway (IBC)` scheduled task is
    triggered AT BOOT. IBC's own `AutoRestartTime` handles the daily
    restart from inside a running IBC session, so that case is covered --
    but if Gateway exits entirely, IBC goes with it and NOTHING starts it
    again until the box reboots.

    That is what happened on 2026-12-20. Gateway went down around the
    weekly IBKR reset, the task showed LastRunTime two days earlier and
    no NextRunTime, and the hub sat logging
    `session recovery attempt 1981 failed` against a Gateway that nobody
    was bringing back. The hub's retry is unbounded and correct; it was
    retrying against nothing.

    "Serving" means the API port is LISTENING, not that a process
    exists -- same reasoning as restart-copier.ps1. Gateway opens 4002
    only after its login completes, so a process at a login prompt, or
    one wedged on a dialog, is not serving and the hub cannot use it.

    Checking by PORT also avoids killing an unrelated java.exe, which a
    process-name check would do.

    A Gateway that is present but not yet listening is treated as STILL
    STARTING and left alone, because login takes 30-60 seconds and
    launching a second IBC on top of it is worse than waiting. Past
    -StaleMinutes it is instead reported as stuck. Restarting a stuck one
    is opt-in (-RestartStale) rather than the default: Gateway may be
    sitting on a 2FA prompt that a person intends to answer, and killing
    it then would take away the session they were about to rescue.

.EXAMPLE
    .\ensure-gateway.ps1
    .\ensure-gateway.ps1 -RestartStale
    .\ensure-gateway.ps1 -Port 4001 -IbcPath 'C:\IBC'
#>
[CmdletBinding()]
param(
    [int]    $Port          = 4002,
    [string] $IbcPath       = 'C:\IBC',
    [string] $StartScript   = 'StartGateway.bat',
    [int]    $StaleMinutes  = 10,
    [string] $JavaPathLike  = '*Jts*',
    [switch] $RestartStale
)

$ErrorActionPreference = 'Stop'

function Write-Step {
    param([string] $Message)
    Write-Output ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message)
}

function Test-GatewayServing {
    param([int] $OnPort)
    $listening = Get-NetTCPConnection -LocalPort $OnPort -State Listen -ErrorAction SilentlyContinue
    if ($null -eq $listening) { return $false }
    return $true
}

function Get-GatewayProcess {
    # Gateway runs as java.exe, but so does anything else on the box that
    # happens to be Java. Match on the executable's PATH as well, or
    # -RestartStale would cheerfully kill an unrelated application.
    # Gateway's java lives under its Jts install, hence the default.
    $java = Get-Process -Name 'java' -ErrorAction SilentlyContinue
    if ($null -eq $java) { return $null }

    $mine = @()
    foreach ($p in $java) {
        $path = $null
        try { $path = $p.Path } catch { $path = $null }
        # A process whose path cannot be read is not assumed to be ours.
        if ($null -ne $path -and $path -like $JavaPathLike) { $mine += $p }
    }
    if ($mine.Count -eq 0) { return $null }
    return $mine
}

if (Test-GatewayServing -OnPort $Port) {
    Write-Step ("Gateway is serving on port {0}; nothing to do" -f $Port)
    exit 0
}

$existing = Get-GatewayProcess

if ($null -ne $existing) {
    # Present but not listening. Either mid-login, or stuck.
    $newest = ($existing | Sort-Object StartTime -Descending | Select-Object -First 1)
    $age = (New-TimeSpan -Start $newest.StartTime -End (Get-Date)).TotalMinutes

    if ($age -lt $StaleMinutes) {
        Write-Step ("Gateway process {0} started {1:N1} min ago and port {2} is not open yet; still starting, leaving it" -f $newest.Id, $age, $Port)
        exit 0
    }

    if (-not $RestartStale) {
        Write-Step ("STUCK: Gateway process {0} has been up {1:N1} min without opening port {2}. Not restarting it (pass -RestartStale to do that); it may be waiting on a 2FA prompt." -f $newest.Id, $age, $Port)
        exit 1
    }

    Write-Step ("Gateway process {0} up {1:N1} min without opening port {2}; stopping it" -f $newest.Id, $age, $Port)
    $existing | Stop-Process -Force
    Start-Sleep -Seconds 5
}

$script = Join-Path $IbcPath $StartScript
if (-not (Test-Path $script)) {
    Write-Step ("Cannot start Gateway: {0} does not exist" -f $script)
    exit 1
}

Write-Step ("Gateway is not serving on port {0}; starting it via {1}" -f $Port, $script)

# Detached, so Gateway does not die with whatever ran this -- the same
# lesson restart-copier.ps1 records for the hub.
Start-Process -FilePath $script -WorkingDirectory $IbcPath -WindowStyle Minimized

# Report whether it actually came up, rather than that we launched it.
# Login takes 30-60s; give it longer than that before calling it failed.
$deadline = (Get-Date).AddSeconds(120)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 5
    if (Test-GatewayServing -OnPort $Port) {
        Write-Step ("Gateway is serving on port {0}" -f $Port)
        exit 0
    }
}

Write-Step ("Started Gateway but port {0} did not open within 120s. Check C:\IBC\Logs for the reason -- a credential or TWS_MAJOR_VRSN mismatch exits with an ERRORLEVEL rather than a dialog." -f $Port)
exit 1
