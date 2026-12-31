<#
.SYNOPSIS
    Bring a fresh Windows box to a running copier. Phase 6 of
    docs/deploy-windows-vps.md, in one script.

.DESCRIPTION
    Written for Windows PowerShell 5.1, which is what the Lightsail
    Windows images ship: no ternary, no ??, no && chaining.

    IDEMPOTENT. Every step checks before it acts, so a re-run after a
    failure resumes rather than starting over, and a re-run after a
    `git pull` is the upgrade path.

    It does NOT create the box, install Python or Node, install IB
    Gateway or IBC, or configure WireGuard. Those are Phases 1-5 and
    they need decisions or a GUI.

.EXAMPLE
    .\bootstrap-vps.ps1
    .\bootstrap-vps.ps1 -Port 8010 -DataRoot C:\GTC
#>
[CmdletBinding()]
param(
    [int]    $Port      = 8010,
    [string] $DataRoot  = 'C:\GTC',
    [string] $BindHost  = '',   # e.g. 10.8.0.1 once WireGuard is up (Phase 3)
    # Skip the UI build on a box with no Node. The hub runs fine; it
    # just serves no dashboard.
    [switch] $SkipUi
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$hub  = Join-Path $repo 'hub'
$ui   = Join-Path $repo 'ui'

function Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Ok($text)   { Write-Host "    $text" -ForegroundColor Green }
function Warn($text) { Write-Host "    $text" -ForegroundColor Yellow }

# --- 1. the data directories -------------------------------------------
# Outside the repo and outside any synced folder: a file copied mid-write
# is a known way to corrupt the record of every open position.
Step "data directories under $DataRoot"
foreach ($d in @((Join-Path $DataRoot 'data'), (Join-Path $DataRoot 'logs'))) {
    if (Test-Path $d) { Ok "$d exists" }
    else { New-Item -ItemType Directory -Force -Path $d | Out-Null; Ok "created $d" }
}

# --- 2. python ----------------------------------------------------------
Step 'python 3.11'
$py = (Get-Command py -ErrorAction SilentlyContinue)
if ($null -eq $py) { throw 'py launcher not found -- install Python 3.11 first (Phase 6 step 1)' }
$ver = & py -3.11 -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 not available to the py launcher -- install it' }
Ok "python $ver"

# --- 3. the venv --------------------------------------------------------
$venv   = Join-Path $hub '.venv'
$vpy    = Join-Path $venv 'Scripts\python.exe'
Step 'virtualenv'
if (Test-Path $vpy) { Ok '.venv exists' }
else {
    Push-Location $hub
    try { & py -3.11 -m venv .venv; Ok 'created hub\.venv' } finally { Pop-Location }
}

Step 'dependencies'
& $vpy -m pip install --quiet --upgrade pip
# -c constraints.txt, NOT just -r. requirements.txt pins what the hub
# installs; constraints.txt pins the full resolved set including the
# transitives, and the comment at the top of requirements.txt is about
# exactly this machine: a clean box resolved anyio 4.16 against 4.14 and
# fastapi 0.162 against 0.139, and the suite hung until CI timed out. A
# VPS is a clean box, and nothing there would have said so.
$req  = Join-Path $hub 'requirements.txt'
$cons = Join-Path $hub 'constraints.txt'
if (-not (Test-Path $cons)) { throw "missing $cons -- do not install without it" }
& $vpy -m pip install --quiet -r $req -c $cons
# ib_async is commented out of requirements.txt on purpose -- the adapter
# lazy-imports it, so a deployment with no IBKR slave should not install
# it -- which makes this the one package an IBKR box adds by hand.
#
# UNVERSIONED HERE ON PURPOSE: constraints.txt already pins it (2.1.0 at
# the time of writing), so the version lives in one place and a bump
# there is picked up without editing this script.
& $vpy -m pip install --quiet ib_async -c $cons
Ok 'requirements + constraints + ib_async'

# --- 4. the .env --------------------------------------------------------
# Gitignored, so a clone never has one. Written only if absent: an
# existing file is the operator's, and overwriting it would silently move
# the database.
Step 'hub\.env'
$envFile = Join-Path $hub '.env'
if (Test-Path $envFile) {
    Ok '.env exists, left alone'
    $existing = Get-Content $envFile -Raw
    foreach ($k in @('TC_HTTP_PORT', 'TC_DB_PATH', 'TC_LOG_DIR')) {
        if ($existing -notmatch $k) { Warn "$k is not set in it -- check it" }
    }
} else {
    $dbPath  = (Join-Path $DataRoot 'data\tradecopier.db') -replace '\\', '/'
    $logPath = (Join-Path $DataRoot 'logs') -replace '\\', '/'
    $lines = @(
        "TC_HTTP_PORT=$Port",
        "TC_DB_PATH=$dbPath",
        "TC_LOG_DIR=$logPath",
        'TC_LOG_LEVEL=INFO'
    )
    if ($BindHost -ne '') {
        # Binding to the WireGuard address rather than * is the hardening
        # step, and it fails at boot if WireGuard is not up yet.
        $lines += "TC_ZMQ_BIND_HOST=$BindHost"
    }
    # NO BOM. `Set-Content -Encoding utf8` on PowerShell 5.1 -- which is
    # what the Lightsail Windows images ship -- writes UTF-8 WITH a byte
    # order mark, and python-dotenv hands the first key over complete
    # with it. pydantic then rejects the settings outright:
    #
    #     ValidationError: 1 validation error for Settings
    #     \ufefftc_http_port
    #       Extra inputs are not permitted
    #
    # The hub exits before it binds anything, and the error names a field
    # that looks almost right, which is the slowest kind to read. .NET's
    # UTF8Encoding($false) is the BOM-less one; ASCII would also do, but
    # this keeps a non-ASCII path working.
    [System.IO.File]::WriteAllLines(
        $envFile, $lines, (New-Object System.Text.UTF8Encoding $false))
    Ok "wrote .env (port $Port, db $dbPath)"
    if ($BindHost -eq '') {
        Warn 'TC_ZMQ_BIND_HOST not set: ZMQ binds every interface. Set it to the'
        Warn 'WireGuard address once Phase 3 is up -- the firewall is the only'
        Warn 'authentication these ports have.'
    }
    # Named because they are SILENT when absent. Both are safety or
    # reporting features that simply do not run, and the only sign of it
    # is one INFO line at startup for the first and nothing at all for the
    # second. Found missing on the first VPS after the hub was already up
    # and copying.
    Warn ''
    Warn 'NOT WRITTEN, because they are secrets -- copy them from the old .env:'
    Warn '  TC_FLEX_TOKEN / TC_FLEX_QUERY_ID   the daily reconciliation against'
    Warn '      IBKR''s own end-of-day statement. Without them there is no'
    Warn '      independent record to check the registry against.'
    Warn '  ODH_COPIER_KEY (environment, not this file) plus enabled:true in'
    Warn '      hub\config\hub_reporter.json -- without it nothing reaches'
    Warn '      ops_hub and this copier never appears there.'
}

# --- 5. the UI ----------------------------------------------------------
# ui/dist is untracked, so a clone has no dashboard at all until this runs.
Step 'UI build'
if ($SkipUi) { Warn 'skipped by -SkipUi; the hub will serve no dashboard' }
elseif ($null -eq (Get-Command npm -ErrorAction SilentlyContinue)) {
    Warn 'npm not found -- install Node, or re-run with -SkipUi. The hub runs'
    Warn 'either way; only the dashboard is missing.'
} else {
    Push-Location $ui
    try {
        if (-not (Test-Path (Join-Path $ui 'node_modules'))) { & npm install --silent }
        & npm run build
        Ok 'ui\dist built'
    } finally { Pop-Location }
}

# --- 6. say what is still manual ---------------------------------------
Step 'what this does not do'
Write-Host @"
    - IB Gateway + IBC          Phases 4-5, and they need a GUI
    - Autologon                 Phase 2, and it is what makes a reboot survive
    - WireGuard                 Phase 3; then re-run with -BindHost 10.8.0.1
    - the scheduled task        Phase 6 step 5: At log on, same user,
                                $vpy run.py, working dir $hub
    - the reporter key          set ODH_COPIER_KEY in the environment rather
                                than editing hub\config\hub_reporter.json,
                                and flip enabled:true there
    - the Flex credentials      TC_FLEX_TOKEN and TC_FLEX_QUERY_ID in .env, or
                                the daily check against IBKR's own statement
                                does not run and says so only once
    - THE SLAVES                they live in the database, not in git. A fresh
                                one is seeded with DEMO rows. Copy
                                tradecopier.db from the old box, or rebuild
                                every route by hand.
"@
Step "then: .\scripts\restart-copier.ps1 -Port $Port"
