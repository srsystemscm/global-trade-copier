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

.NOTES
    STALENESS IS MEASURED ON THE PORT, NOT ON THE PROCESS.

    It used to be measured on the process, and that made the guard blind
    to the failure mode that actually happens. On 2026-12-31 the daily
    restart needed a fresh login dialog, the RDP session had been left
    Disconnected, and with no rendering desktop the dialog was never
    drawn. IBC gave up after 60 seconds (`exit code=1112`) and
    StartGateway.bat launched it again, over and over.

    Every retry is a NEW java.exe. The old check asked how old the
    newest Gateway process was, so the answer was always "under a
    minute", so the verdict was always `still starting, leaving it` --
    for nine hours and twenty-three minutes, through the whole US
    trading afternoon, at five-minute intervals, in a log nobody could
    read as anything but healthy-looking activity.

    The question the guard has to ask is how long the PORT has been
    closed, which no single process knows. So it is kept in -StatePath
    across runs. A gap in observation longer than
    -ObservationGapMinutes means the guard itself was not running, and
    the marker is not trusted -- otherwise a week-old file would make
    the first run after a reboot kill a Gateway that is thirty seconds
    into a perfectly normal login.

    SECOND: IT USED TO LAUNCH A RETRY LOOP ON TOP OF A RETRY LOOP.

    The only thing checked before launching was whether a java.exe
    existed. Between IBC's retries there is a window with no java at
    all, and landing in that window meant starting a SECOND
    StartGateway.bat beside the first. On 2026-12-31 the guard's own
    17:35, 23:40 and 02:00 launches each added another loop, and the
    box ended the night with duplicate Gateway instances competing for
    IBKR's one session per username -- the guard manufacturing the
    outage it exists to prevent.

    So the launcher is now looked for by name, and a restart that has
    already been attempted is not attempted again until
    -RestartCooldownMinutes has passed. The cooldown matters as much as
    the detection: without it, a stale port plus a failing start is a
    kill-and-relaunch every five minutes forever, which is the same bug
    wearing the guard's uniform.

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
    # Minutes the PORT may stay closed before Gateway is called stuck.
    # Login takes 30-60s and a daily restart a few minutes; a quarter of
    # an hour of a closed port is not a slow start.
    [int]    $StaleMinutes  = 15,
    [string] $JavaPathLike  = '*Jts*',
    [string] $LogPath       = 'C:\GTC\logs\guard.log',
    # How long the port has been closed cannot be read from any process,
    # because the failure that matters churns through a new one every
    # minute. It is remembered here instead.
    [string] $StatePath     = 'C:\GTC\state\gateway-guard.txt',
    # Longer than this between runs and the guard was not running, so
    # the marker describes an outage nobody was watching. Three times
    # the five-minute schedule, which tolerates a slow run or a missed
    # trigger without trusting a marker from last week.
    [int]    $ObservationGapMinutes = 20,
    # Having killed and relaunched once, wait this long before doing it
    # again. Otherwise a start that fails turns the guard itself into
    # the five-minute restart loop it is meant to break.
    [int]    $RestartCooldownMinutes = 15,
    # The retry loop is driven by StartGateway.bat, which survives the
    # java processes it launches. Matched on the command line, since
    # every one of them is cmd.exe.
    [string] $LauncherMatch = '*StartGateway*',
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

function Get-GatewayLauncher {
    <#
        The StartGateway.bat processes, which are what actually retry.

        Looking only for java.exe is what let this script stack a second
        retry loop onto a first: IBC exits, the batch file loops, and in
        the gap before the next java starts there is nothing named java
        on the box at all. A guard that asks "is Gateway running?" hears
        "no" and launches another launcher.

        cmd.exe is the process name for a running .bat, so the command
        line is the only thing that distinguishes ours.
    #>
    $procs = $null
    try {
        $procs = Get-CimInstance -ClassName Win32_Process -Filter "Name='cmd.exe'" -ErrorAction Stop
    } catch {
        # Without CIM we cannot tell, and on the start path "cannot tell"
        # has to mean "do not launch another" -- but returning $null here
        # would mean the opposite. Say so loudly and let the java checks
        # carry what they can.
        Write-Step ("Could not enumerate processes to look for a '{0}' launcher ({1}). Proceeding on the java checks alone." -f $LauncherMatch, $_.Exception.Message)
        return $null
    }
    if ($null -eq $procs) { return $null }

    $mine = @()
    $unreadable = 0
    foreach ($p in $procs) {
        if ($null -eq $p.CommandLine) {
            # Win32_Process returns a null CommandLine for a process
            # across a privilege boundary. Gateway's launcher runs
            # elevated, so a guard that is not elevated cannot read it
            # and will conclude nothing is retrying -- the exact wrong
            # answer on the start path. This is only reached while the
            # port is closed, so it is not routine noise.
            $unreadable = $unreadable + 1
            continue
        }
        if ($p.CommandLine -like $LauncherMatch) { $mine += $p }
    }
    if ($unreadable -gt 0 -and $mine.Count -eq 0) {
        Write-Step ("{0} cmd.exe process(es) have a command line this guard cannot read, so a '{1}' launcher could be running unseen. Run the guard's scheduled task with -RunLevel Highest." -f $unreadable, $LauncherMatch)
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

function Read-GuardState {
    <#
        DownSince, LastChecked and LastRestart, or $null for each that
        the file does not carry. An unreadable or half-written file
        reads as "nothing known", which costs one -StaleMinutes of
        patience and never costs a wrong kill.
    #>
    $state = @{ DownSince = $null; LastChecked = $null; LastRestart = $null }
    if (-not $StatePath) { return $state }
    if (-not (Test-Path $StatePath)) { return $state }

    try {
        foreach ($line in (Get-Content -Path $StatePath -ErrorAction Stop)) {
            $parts = $line -split '=', 2
            if ($parts.Count -ne 2) { continue }

            $when = $null
            try {
                $when = [datetime]::Parse(
                    $parts[1].Trim(),
                    [cultureinfo]::InvariantCulture,
                    [System.Globalization.DateTimeStyles]::RoundtripKind)
            } catch {
                $when = $null
            }
            if ($null -eq $when) { continue }

            switch ($parts[0].Trim()) {
                'down-since'   { $state.DownSince   = $when }
                'last-checked' { $state.LastChecked = $when }
                'last-restart' { $state.LastRestart = $when }
            }
        }
    } catch {
        # A guard that refuses to run because its notes are unreadable
        # is worse than one that starts counting again.
    }
    return $state
}

function Write-GuardState {
    param([hashtable] $State)
    if (-not $StatePath) { return }
    try {
        $dir = Split-Path -Parent $StatePath
        if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

        $lines = @()
        if ($null -ne $State.DownSince)   { $lines += ("down-since={0}"   -f $State.DownSince.ToString('o')) }
        if ($null -ne $State.LastChecked) { $lines += ("last-checked={0}" -f $State.LastChecked.ToString('o')) }
        if ($null -ne $State.LastRestart) { $lines += ("last-restart={0}" -f $State.LastRestart.ToString('o')) }
        Set-Content -Path $StatePath -Value $lines -Encoding utf8
    } catch {
        # Same reasoning as the log: bookkeeping never breaks the restart.
    }
}

function Clear-GuardState {
    if (-not $StatePath) { return }
    try {
        if (Test-Path $StatePath) { Remove-Item -Path $StatePath -Force }
    } catch {
        # If the marker cannot be cleared the next outage is measured
        # from a stale time, which -ObservationGapMinutes already
        # protects against.
    }
}

$now = Get-Date

if (Test-GatewayServing -OnPort $Port) {
    # The outage, if there was one, is over. Forget it, so the next one
    # is measured from its own beginning.
    Clear-GuardState
    Write-Step ("Gateway is serving on port {0}; nothing to do" -f $Port)
    exit 0
}

# --------------------------------------------------------------------
# How long has the PORT been closed?
#
# Not "how old is this process". A Gateway that cannot draw its login
# dialog is replaced every minute by IBC, so the newest process is
# always seconds old and the old check read nine hours of failure as a
# permanent fresh start.
# --------------------------------------------------------------------
$prior = Read-GuardState
$state = @{ DownSince = $now; LastChecked = $now; LastRestart = $null }

if ($null -ne $prior.DownSince -and $prior.DownSince -le $now) {
    $gap = $ObservationGapMinutes + 1
    if ($null -ne $prior.LastChecked) {
        $gap = (New-TimeSpan -Start $prior.LastChecked -End $now).TotalMinutes
    }

    if ($gap -le $ObservationGapMinutes) {
        $state.DownSince   = $prior.DownSince
        $state.LastRestart = $prior.LastRestart
    } else {
        Write-Step ("The last check recorded was {0:N1} min ago, over the {1} min gap, so the guard was not running throughout; measuring this outage from now rather than from a marker nobody was watching" -f $gap, $ObservationGapMinutes)
    }
}

Write-GuardState -State $state
$downMinutes = (New-TimeSpan -Start $state.DownSince -End $now).TotalMinutes

$existing  = Get-GatewayProcess
$launchers = Get-GatewayLauncher

if ($downMinutes -lt $StaleMinutes) {
    # Inside the budget. Something may well be mid-login -- but say what
    # is actually there, because "still starting" printed over a crash
    # loop is the line that made nine hours look like nothing.
    if ($null -ne $launchers) {
        $ids = ($launchers | ForEach-Object { $_.ProcessId }) -join ', '
        Write-Step ("Port {0} has been closed {1:N1} of {2} min and a '{3}' launcher is already running (pid {4}); leaving it to finish rather than starting a second one" -f $Port, $downMinutes, $StaleMinutes, $LauncherMatch, $ids)
        exit 0
    }
    if ($null -ne $existing) {
        $newest = ($existing | Sort-Object StartTime -Descending | Select-Object -First 1)
        Write-Step ("Port {0} has been closed {1:N1} of {2} min and Gateway process {3} is running; still starting, leaving it" -f $Port, $downMinutes, $StaleMinutes, $newest.Id)
        exit 0
    }
    # Nothing running at all and nothing retrying: Gateway exited and
    # took IBC with it. That is the 2026-12-20 case, and there is
    # nothing to wait for. Fall through and start it.
    Write-Step ("Port {0} has been closed {1:N1} min and neither Gateway nor a launcher is running; nothing is trying to bring it back" -f $Port, $downMinutes)
} else {
    if (-not $RestartStale) {
        Write-Step ("STUCK: port {0} has been closed {1:N1} min and -RestartStale is off, so nothing is being done about it. On an unattended box this means it stays down." -f $Port, $downMinutes)
        exit 1
    }

    if ($null -ne $state.LastRestart) {
        $sinceRestart = (New-TimeSpan -Start $state.LastRestart -End $now).TotalMinutes
        if ($sinceRestart -lt $RestartCooldownMinutes) {
            # Restarting again now is how a guard becomes the loop. Let
            # the attempt that is already in flight fail properly first.
            Write-Step ("Port {0} has been closed {1:N1} min, but a restart was attempted {2:N1} min ago; waiting out the {3} min cooldown rather than stacking another launch" -f $Port, $downMinutes, $sinceRestart, $RestartCooldownMinutes)
            exit 1
        }
    }

    # Tear down the whole failing attempt, launcher first. Killing only
    # java leaves the batch file to start another one seconds later, and
    # then there are two.
    if ($null -ne $launchers) {
        $ids = ($launchers | ForEach-Object { $_.ProcessId }) -join ', '
        Write-Step ("Port {0} has been closed {1:N1} min with a '{2}' launcher still retrying (pid {3}); stopping the retry loop" -f $Port, $downMinutes, $LauncherMatch, $ids)
        foreach ($l in $launchers) {
            try { Stop-Process -Id $l.ProcessId -Force -ErrorAction Stop } catch {
                Write-Step ("Could not stop launcher {0}: {1}" -f $l.ProcessId, $_.Exception.Message)
            }
        }
    }
    if ($null -ne $existing) {
        $ids = ($existing | ForEach-Object { $_.Id }) -join ', '
        Write-Step ("Port {0} has been closed {1:N1} min; stopping Gateway process {2}" -f $Port, $downMinutes, $ids)
        $existing | Stop-Process -Force
    }
    if ($null -ne $launchers -or $null -ne $existing) {
        Start-Sleep -Seconds 5
        $launchers = Get-GatewayLauncher
    }
}

if ($null -ne $launchers) {
    # Either it survived the kill, or one appeared while we were
    # deciding. Launching beside it is the duplicate-login mistake.
    $ids = ($launchers | ForEach-Object { $_.ProcessId }) -join ', '
    Write-Step ("A '{0}' launcher is still running (pid {1}) after being asked to stop. NOT starting another; two of them compete for IBKR's one session per username. Check: Get-CimInstance Win32_Process | Where-Object Name -eq cmd.exe | Select ProcessId,CommandLine" -f $LauncherMatch, $ids)
    exit 1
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

Write-Step ("Gateway is not serving on port {0} ({1:N1} min); starting it via {2}" -f $Port, $downMinutes, $script)

# Record the attempt BEFORE making it. A launch that hangs this script,
# or a box that reboots mid-start, must still count as an attempt, or
# the next run restarts on top of it.
$state.LastRestart = $now
Write-GuardState -State $state

# Detached, so Gateway does not die with whatever ran this -- the same
# lesson restart-copier.ps1 records for the hub.
Start-Process -FilePath $script -WorkingDirectory $IbcPath -WindowStyle Minimized

# Report whether it actually came up, rather than that we launched it.
# Login takes 30-60s; give it longer than that before calling it failed.
$deadline = (Get-Date).AddSeconds(120)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 5
    if (Test-GatewayServing -OnPort $Port) {
        Clear-GuardState
        Write-Step ("Gateway is serving on port {0}" -f $Port)
        exit 0
    }
}

# The marker is deliberately LEFT in place. The next run needs to know
# this outage started when it started, not when it last looked, or the
# budget resets every five minutes and nothing ever escalates.
Write-Step ("Started Gateway but port {0} did not open within 120s. Check C:\IBC\Logs for the reason -- 'exit code=1112' with 'failed to display login dialog' means the desktop was not rendering (an RDP session left Disconnected), not a credential problem. A TWS_MAJOR_VRSN mismatch exits with an ERRORLEVEL rather than a dialog." -f $Port)
exit 1
