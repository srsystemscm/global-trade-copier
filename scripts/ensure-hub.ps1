<#
.SYNOPSIS
    Start the copier hub if it is not answering. Safe to run on a
    schedule.

.DESCRIPTION
    Written for Windows PowerShell 5.1, which is what a Windows VPS has:
    no ternary, no ?? and no && chaining.

    The gap this closes: the `GTC Hub` scheduled task is triggered AT
    BOOT, so nothing restarts the hub if it stops while the box stays up.

    On 2026-12-26 at 06:44 the hub stopped. The box did not reboot until
    the 27th, IB Gateway recovered on its own that morning, and the
    copier stayed dead until somebody opened an RDP session on the 28th
    and happened to look. We had already built exactly this for Gateway
    (ensure-gateway.ps1) and not for the hub, which is the more important
    of the two: a dead Gateway is a copier that cannot reach one broker,
    a dead hub is no copier at all.

    "Answering" means /health responds, not that a process exists -- the
    same standard restart-copier.ps1 uses, and for the same reason: the
    hub binds its ZMQ ports before its HTTP one and can sit in startup
    for up to a minute, so a process check reports success while nothing
    is listening yet.

    THE DANGEROUS CASE is a hub that is alive but not answering. Starting
    a second one then would put two engines on one database, and
    CLAUDE.md is unambiguous: two hubs must never manage the same
    positions. restart-copier.ps1 stops by PORT, so a wedged hub that has
    released 8010 is invisible to it and would NOT be stopped before the
    new one starts. This script therefore identifies the hub by its
    COMMAND LINE and refuses to start anything while a candidate exists
    that it cannot rule out.

    Restarting a wedged hub is on by default, which is the opposite of
    how ensure-gateway.ps1 shipped. That script defaulted to leaving a
    stuck Gateway alone and spent six days declining to act; the lesson
    applies here with more force, because there is no 2FA prompt a person
    might be about to answer -- a hub that is not serving /health is
    simply broken.

.EXAMPLE
    .\ensure-hub.ps1
    .\ensure-hub.ps1 -RestartStale:$false
    .\ensure-hub.ps1 -Port 8010 -RepoPath 'C:\GTC\repo'
#>
[CmdletBinding()]
param(
    [int]    $Port          = 8010,
    [string] $RepoPath      = 'C:\GTC\repo',
    [int]    $StaleMinutes  = 5,
    [string] $LogPath       = 'C:\GTC\logs\guard.log',
    [bool]   $RestartStale  = $true
)

$ErrorActionPreference = 'Stop'

function Write-Step {
    param([string] $Message)
    $line = "[{0}] hub: {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Output $line
    if ($LogPath) {
        try {
            $dir = Split-Path -Parent $LogPath
            if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
            Add-Content -Path $LogPath -Value $line -Encoding utf8
        } catch {
            # Never let logging break the thing that restarts the copier.
        }
    }
}

function Test-HubAnswering {
    param([int] $OnPort)
    try {
        $r = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/health" -f $OnPort) `
                               -UseBasicParsing -TimeoutSec 5
        if ($r.StatusCode -eq 200) { return $true }
        return $false
    } catch {
        return $false
    }
}

function Get-HubProcess {
    <#
        The hub is a python.exe running run.py out of the repo. Matching
        on the command line rather than the image name matters: a VPS can
        have several python.exe -- a test run, the UI's dev server -- and
        killing by name would take them with it. That reasoning is
        restart-copier.ps1's, which stops by PORT for the same purpose;
        here the port may already have been released, so the command line
        is what is left to go on.

        BOTH conditions, not either. An earlier draft accepted
        "*run.py*" on its own and promptly matched an unrelated
        `...\scratchpad\verify\run.py` on a developer machine -- a
        process it would then have killed as a wedged hub. `run.py` is a
        very common name; what makes it OURS is living under the repo.

        restart-copier.ps1 launches it as `"<repo>\hub\.venv\Scripts\
        python.exe" run.py`, so the interpreter's own path carries the
        repo even though the script argument is bare.
    #>
    $procs = @()
    try {
        $procs = @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction Stop)
    } catch {
        return $null
    }
    if ($procs.Count -eq 0) { return $null }

    $root = $RepoPath.TrimEnd('\', '/')

    $mine = @()
    foreach ($p in $procs) {
        $cmd = $p.CommandLine
        if ($null -eq $cmd) { continue }
        if ($cmd -like ("*{0}*" -f $root) -and $cmd -like "*run.py*") { $mine += $p }
    }
    if ($mine.Count -eq 0) { return $null }
    return $mine
}

function Test-UnidentifiedPython {
    <#
        True when a python.exe exists whose command line could not be
        read. Unlike the Gateway case there is no second opinion to fall
        back on, and the cost of guessing wrong is two engines on one
        database -- so an unreadable one blocks a start.
    #>
    $procs = @()
    try {
        $procs = @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction Stop)
    } catch {
        # Could not enumerate at all. Assume the worst and do not start.
        return $true
    }
    foreach ($p in $procs) {
        if ($null -eq $p.CommandLine) { return $true }
    }
    return $false
}

if (Test-HubAnswering -OnPort $Port) {
    Write-Step ("answering on port {0}; nothing to do" -f $Port)
    exit 0
}

$existing = Get-HubProcess

if ($null -ne $existing) {
    $newest = ($existing | Sort-Object CreationDate -Descending | Select-Object -First 1)
    $age = (New-TimeSpan -Start $newest.CreationDate -End (Get-Date)).TotalMinutes

    if ($age -lt $StaleMinutes) {
        Write-Step ("process {0} started {1:N1} min ago and /health is not up yet; still starting, leaving it" -f $newest.ProcessId, $age)
        exit 0
    }

    if (-not $RestartStale) {
        Write-Step ("STUCK: process {0} has been up {1:N1} min without answering /health, and -RestartStale is off, so it is being left alone." -f $newest.ProcessId, $age)
        exit 1
    }

    # Stop it BY PID. It is identified, and it must be gone before a new
    # one starts -- two engines on one database is the outcome every
    # other precaution here exists to avoid.
    foreach ($p in $existing) {
        Write-Step ("stopping wedged process {0} ({1:N1} min, not answering /health)" -f $p.ProcessId, $age)
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
        } catch {
            Write-Step ("could not stop process {0}: {1}. NOT starting another." -f $p.ProcessId, $_.Exception.Message)
            exit 1
        }
    }
    Start-Sleep -Seconds 5
} elseif (Test-UnidentifiedPython) {
    Write-Step "a python.exe is running whose command line could not be read, and it may be the hub. NOT starting another; two engines on one database is worse than a hub that is down."
    exit 1
}

$script = Join-Path $RepoPath 'scripts\restart-copier.ps1'
if (-not (Test-Path $script)) {
    Write-Step ("cannot start: {0} does not exist" -f $script)
    exit 1
}

Write-Step ("not answering on port {0}; starting it via {1}" -f $Port, $script)

# restart-copier.ps1 starts the hub DETACHED and waits for /health, so
# "started" already means answering rather than merely launched.
& powershell.exe -ExecutionPolicy Bypass -NonInteractive -File $script -Port $Port | ForEach-Object {
    Write-Step ("  {0}" -f $_)
}

if (Test-HubAnswering -OnPort $Port) {
    Write-Step ("answering on port {0}" -f $Port)
    exit 0
}

Write-Step ("started it but port {0} is still not answering. Check C:\GTC\logs\hub.log." -f $Port)
exit 1
