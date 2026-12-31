<#
.SYNOPSIS
    Report this box's health to healthchecks.io. The ABSENCE of a ping is
    the alert, so this must stay silent when things are broken.

.DESCRIPTION
    Written for Windows PowerShell 5.1, which is what a Windows VPS has:
    no ternary, no ?? and no && chaining. PS7-only syntax has silently
    broken restart tracking in this fleet before.

    Nothing running on this box can report its own death, which is the
    gap every outage in December fell through. Gateway stopped serving on
    2026-12-20, the hub stopped on 12-26, and nobody knew until an RDP
    session on the 28th. The guards (ensure-gateway.ps1, ensure-hub.ps1)
    restart things; they cannot tell you when they could not. This can.

    TWO FAILURE MODES, reported differently, because they are different:

    - The box is gone -- powered off, network dead, task not running. No
      ping arrives, and healthchecks.io raises the alarm once the period
      and grace expire. Silence is the signal, which is why a ping must
      NEVER be sent on a path that has not actually verified health.

    - The box is alive and the copier is broken. Silence would work
      eventually, but /fail says so NOW rather than waiting out the grace
      period, and carries the reason with it.

    "Healthy" means Gateway's API port is LISTENING and the hub answers
    /status -- the same standard used everywhere else here: serving, not
    merely present. A process check would report success while nothing
    was listening, which is the exact state that cost 33 hours on 12-31.

    THE UUID IS NOT IN GIT. Anyone holding it can send pings and keep the
    check green for a box that is dead, so it lives at -UuidFile outside
    the repo, next to the database and the logs. Without it this script
    refuses to run rather than silently never pinging -- a heartbeat that
    cannot go green is worse than none, because the alert it raises is
    about itself.

.EXAMPLE
    .\heartbeat.ps1
    .\heartbeat.ps1 -Uuid '0000-your-check-uuid'
    .\heartbeat.ps1 -UuidFile 'C:\GTC\heartbeat-uuid.txt'
#>
[CmdletBinding()]
param(
    [string] $Uuid      = '',
    [string] $UuidFile  = 'C:\GTC\heartbeat-uuid.txt',
    [int]    $GwPort    = 4002,
    [int]    $HubPort   = 8010,
    [string] $LogPath   = 'C:\GTC\logs\guard.log',
    [int]    $TimeoutSec = 10
)

$ErrorActionPreference = 'Stop'

# Windows PowerShell 5.1 negotiates whatever .NET's default is, which on
# a Windows Server image is still SSL3/TLS 1.0. hc-ping.com requires TLS
# 1.2, so without this every ping throws before leaving the box and the
# check goes red for a perfectly healthy machine -- the exact failure
# mode this script exists to avoid raising. Seen on this VPS 2026-12-31.
try {
    [Net.ServicePointManager]::SecurityProtocol =
        [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
    # Older .NET without Tls12 in the enum. Nothing to do but continue
    # and let the ping report its own failure.
}

function Write-Step {
    param([string] $Message)
    $line = "[{0}] heartbeat: {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Output $line
    if ($LogPath) {
        try {
            $dir = Split-Path -Parent $LogPath
            if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
            Add-Content -Path $LogPath -Value $line -Encoding utf8
        } catch {
            # Never let logging break the thing that reports health.
        }
    }
}

function Resolve-Uuid {
    # Parameter, then environment, then the file. The file is the one the
    # scheduled task actually uses: a task does not reliably inherit a
    # user environment variable, and that is a quiet way to never ping.
    if ($Uuid) { return $Uuid.Trim() }
    if ($env:TC_HC_UUID) { return $env:TC_HC_UUID.Trim() }
    if (Test-Path $UuidFile) {
        $v = (Get-Content $UuidFile -Raw -ErrorAction SilentlyContinue)
        if ($v) {
            # Tolerate a whole URL being pasted in, since that is what
            # healthchecks.io shows you.
            $v = $v.Trim()
            if ($v -match '([0-9a-fA-F-]{36})') { return $Matches[1] }
            return $v
        }
    }
    return ''
}

function Test-GatewayServing {
    $c = Get-NetTCPConnection -LocalPort $GwPort -State Listen -ErrorAction SilentlyContinue
    if ($null -eq $c) { return $false }
    return $true
}

function Test-HubAnswering {
    try {
        $r = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/status" -f $HubPort) `
                               -UseBasicParsing -TimeoutSec $TimeoutSec
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

$script:LastPingError = ''

function Send-Ping {
    <#
        Reports WHY it failed, not just that it did. The first version
        returned a bare $false and logged "the ping could NOT be sent
        (no outbound network?)" -- which covered a wrong UUID, a TLS
        mismatch and a genuinely offline box with one guess, and sent
        the reader looking at the firewall when the cause was neither.
    #>
    param([string] $Id, [string] $Suffix, [string] $Body)
    $url = "https://hc-ping.com/{0}{1}" -f $Id, $Suffix
    $script:LastPingError = ''
    try {
        if ($Body) {
            Invoke-WebRequest -Uri $url -Method Post -Body $Body `
                              -UseBasicParsing -TimeoutSec $TimeoutSec | Out-Null
        } else {
            Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec $TimeoutSec | Out-Null
        }
        return $true
    } catch {
        $status = $null
        try { $status = [int]$_.Exception.Response.StatusCode } catch { $status = $null }

        if ($status -eq 404 -or $status -eq 400) {
            # healthchecks.io answered, so the network is fine. 404 means
            # a well-formed UUID that is not a check; 400 means it is not
            # even a UUID -- which is what a box still holding the
            # literal <uuid> placeholder returns, and is the first thing
            # every new box gets wrong.
            $script:LastPingError = ("healthchecks.io returned {0}, so the network is fine and the UUID is not: check whether {1} still holds the literal placeholder (a real one is 36 characters)." -f $status, $UuidFile)
        } elseif ($null -ne $status) {
            $script:LastPingError = ("healthchecks.io returned HTTP {0}" -f $status)
        } else {
            # Never reached it: DNS, firewall, proxy or TLS.
            $script:LastPingError = ("could not reach hc-ping.com: {0}" -f $_.Exception.Message)
        }
        return $false
    }
}

$id = Resolve-Uuid
if (-not $id) {
    Write-Step ("NO CHECK CONFIGURED. Put the healthchecks.io check UUID in {0} (or set TC_HC_UUID). Nothing is being reported until you do." -f $UuidFile)
    exit 1
}

$gw  = Test-GatewayServing
$hub = Test-HubAnswering

if ($gw -and $hub) {
    if (Send-Ping -Id $id -Suffix '' -Body '') {
        Write-Step "healthy; pinged"
        exit 0
    }
    # The box is fine; the alert that follows will be a false alarm, so
    # say exactly why here, where it can be seen.
    Write-Step ("healthy, but the ping was NOT sent. {0} The check will go red for a healthy box." -f $script:LastPingError)
    exit 1
}

# Alive enough to run this, and broken. Say so now rather than letting
# the grace period expire, and carry the reason.
$why = @()
if (-not $gw)  { $why += ("IB Gateway is not serving port {0}" -f $GwPort) }
if (-not $hub) { $why += ("the hub is not answering on port {0}" -f $HubPort) }
$reason = ($why -join '; ')

Write-Step ("UNHEALTHY: {0}" -f $reason)
if (Send-Ping -Id $id -Suffix '/fail' -Body $reason) {
    Write-Step "reported /fail"
} else {
    # Silence still works: no ping means the check goes red on its own.
    Write-Step ("could not report /fail ({0}); the missing ping will raise it instead" -f $script:LastPingError)
}
exit 1
