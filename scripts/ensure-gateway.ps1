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
    -StaleMinutes it is stuck, and IS restarted.

    That default was originally off, on the reasoning that Gateway might
    be holding a 2FA prompt a person intends to answer. It cost six days:
    from 2026-12-20 to 12-27 this script ran every five minutes against a
    Gateway that was present and not serving, and declined to act each
    time, exactly as written. Nobody answers a prompt on a box nobody is
    looking at, so "wait for a human" resolved to "stay down forever".
    Pass -RestartStale:$false on a box someone actually sits at.

    The two uncertainties pull opposite ways, which is the subtle part.
    For KILLING, an unidentifiable java.exe must be left alone. For
    STARTING, the same unidentifiable process must BLOCK a launch, since
    IBKR allows one session per username and a duplicate login
    disconnects the one the hub is using.

    Everything it decides goes to -LogPath, because a scheduled task's
    stdout goes nowhere and a guard whose decisions are invisible is
    indistinguishable from one that is not running.

.EXAMPLE
    .\ensure-gateway.ps1
    .\ensure-gateway.ps1 -RestartStale:$false
    .\ensure-gateway.ps1 -Port 4001 -IbcPath 'C:\IBC'
#>
[CmdletBinding()]
param(
    [int]    $Port          = 4002,
    [string] $IbcPath       = 'C:\IBC',
    [string] $StartScript   = 'StartGateway.bat',
    [int]    $StaleMinutes  = 15,
    [string] $JavaPathLike  = '*Jts*',
    [string] $LogPath       = 'C:\GTC\logs\guard.log',
    # DEFAULTS ON. It did not, and that is why Gateway sat broken from
    # 2026-12-20 to 12-27 while this script ran every five minutes and
    # decided, correctly by its own rules, to do nothing. The reasoning
    # for off was that Gateway might be holding a 2FA prompt a person
    # means to answer -- but on an unattended box nobody ever answers it,
    # so "wait for a human" is the same as "stay down forever".
    # -RestartStale:$false restores the old behaviour for a box someone
    # is actually sitting at.
    [bool]   $RestartStale  = $true
)

$ErrorActionPreference = 'Stop'

function Write-Step {
    param([string] $Message)
    $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Output $line
    # A scheduled task's stdout goes nowhere, so without this the guard's
    # decisions are invisible -- which is how six days of it declining to
    # act went unnoticed until someone opened an RDP session and looked.
    if ($LogPath) {
        try {
            $dir = Split-Path -Parent $LogPath
            if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
            Add-Content -Path $LogPath -Value $line -Encoding utf8
        } catch {
            # Never let logging break the thing that restarts the broker.
        }
    }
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
        if ($null -ne $path -and $path -like $JavaPathLike) { $mine += $p }
    }
    if ($mine.Count -eq 0) { return $null }
    return $mine
}

function Test-UnidentifiedJava {
    <#
        True when a java.exe is running that we could NOT positively
        identify -- its Path did not match, or could not be read at all
        (Gateway runs elevated, and Path throws Access Denied across a
        privilege boundary).

        This exists because the two uncertainties pull opposite ways. For
        KILLING, "I cannot tell what this is" must mean leave it alone.
        For STARTING, the same words must mean do not launch another --
        IBKR allows one session per username, so a duplicate login
        disconnects the session the hub is using. Treating unknown as
        "absent" on the start path would make this script cause the
        outage it exists to prevent.
    #>
    $java = Get-Process -Name 'java' -ErrorAction SilentlyContinue
    if ($null -eq $java) { return $false }

    foreach ($p in $java) {
        $path = $null
        try { $path = $p.Path } catch { $path = $null }
        if ($null -eq $path -or -not ($path -like $JavaPathLike)) { return $true }
    }
    return $false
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
        Write-Step ("STUCK: Gateway process {0} has been up {1:N1} min without opening port {2}, and -RestartStale is off, so it is being left alone. On an unattended box this means it stays down." -f $newest.Id, $age, $Port)
        exit 1
    }

    Write-Step ("Gateway process {0} up {1:N1} min without opening port {2}; stopping it" -f $newest.Id, $age, $Port)
    $existing | Stop-Process -Force
    Start-Sleep -Seconds 5
}

if (Test-UnidentifiedJava) {
    # Not ours as far as we can tell, but we cannot prove it is not
    # Gateway either. Launching now risks a duplicate login, which
    # disconnects whatever session the hub is on. Say so and wait.
    Write-Step ("A java.exe is running that does not match '{0}' and may be Gateway. NOT starting another; a duplicate login would disconnect the live session. Check: Get-Process java | Select Id,StartTime,Path" -f $JavaPathLike)
    exit 1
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
