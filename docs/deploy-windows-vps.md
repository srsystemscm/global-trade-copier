# Deploying the hub + IB Gateway on a Windows VPS

Build runbook for the box that runs **IB Gateway and the copier hub together**.
Written 2026-10-30, for the IBKR paper leg (`DUR314653`).

> **`deploy/` in this repo is the old Linux path** (`provision.sh`,
> `tradecopier-hub.service`, `nginx.conf`, `ufw-rules.sh`, July 2026). It
> predates the IBKR work and is *not* what this runbook uses. Ignore it, or
> delete it once this is proven.

## Status -- 2026-12-10

Marked so this reads as a live checklist rather than a one-time write-up.
**The box does not exist yet**: everything below runs on Chris's
production PC, which is the reason for the move -- the engine has to run
all the time and that machine cannot.

| Phase | State |
|---|---|
| 0 before the box | mostly answered. **Gateway has never prompted for 2FA** on the `DUR314653` paper account (Client Portal does), so hands-off seven days a week looks likely -- unproven across an unattended Sunday boundary, and re-check on a live account. Plan and region not chosen. A second IBKR username is an optional, unconfirmed route. |
| 1 the instance | not started. **Plan settled: 4 GB / 2 vCPU** -- no slave terminal runs on this box |
| 2 autologon | not started |
| 3 WireGuard | not started |
| 4 IB Gateway | runs on the production PC on 4002; nothing installed on a VPS |
| 5 IBC | not started -- no IBC on this machine |
| 6 the hub | runs on the production PC from the repo checkout; four steps below have changed since this was written |
| 7 heartbeat | not started. **The snippet below had the wrong port** -- fixed |
| 8 verification | steps 1-3 effectively proven on the production PC, never on a VPS. Step 4 (reboot with a position open) unproven anywhere. Step 5: Gateway's daily auto-restart is confirmed working; the hub's recovery across it is not |

**Phase 0 step 1 is mostly answered** and the answer is the good one:
Gateway has never asked for 2FA here, so "The weekly tap" may not apply.
It is not proven across an unattended Sunday, and it can change on a
live account -- but it does not block the build either way. The tap, if
it appears, is a push notification approved from the phone rather than
an RDP session.

The next real step is therefore **Phase 1**: create the instance, at
**4 GB / 2 vCPU**. The slave-terminal question in step 2 is settled --
none run here.

### What has changed in the hub since 2026-10-30

Four of these matter to an unattended box and none existed when this
runbook was written:

- A slave whose broker is not reachable at startup is now RETRIED every
  60s, forever, instead of being left out until someone restarts the hub
  (`33072ec`, codex L-42). On a box where Gateway and the hub both start
  at logon, the hub winning that race is the normal case, not an edge
  one -- this phase used to end with two live accounts uncopied.
- The master bridge is **1.10**. Below 1.09 a leaked ZeroMQ reference
  count could brick a master permanently across reboots, curable only by
  clearing MT4 global variables by hand (codex L-39). Deploy 1.10 to
  every master box before they are unattended.
- The contract roll has a calendar floor (`days_before_expiry`). Without
  it, a stalled volume feed means nothing rolls and a position reaches
  expiry (codex A-25).
- A rolled position keeps a stop it can survive (codex L-41).

Also now true, and not in the steps below:

- **The hub answers on 8010, not 8000.** `hub/.env` sets
  `TC_HTTP_PORT=8010`.
- **The UI is built output.** `ui/dist` is untracked, so the box needs
  `cd ui; npm run build` or it serves nothing.
- `hub/.env` also moves the database and log off any synced folder:
  `TC_DB_PATH`, `TC_LOG_DIR`.

---

## Why these two live on one box

IB Gateway's API socket has **no authentication**. Its only controls are
"listen on localhost" and a Trusted IPs allowlist. A remote hub would mean
either binding an unauthenticated plaintext order-entry socket to `0.0.0.0`,
or running a tunnel to fake locality. Co-locating removes the problem: the
adapter already defaults to `127.0.0.1`, so this is a one-line port change.

Second reason: Gateway force-restarts daily. On localhost a restart is
unambiguous -- the socket is gone, then it is back. Across a tunnel, a network
blip and a Gateway restart are indistinguishable to the adapter.

Three roles, three boxes:

| Box | Runs | OS |
|---|---|---|
| Existing MT4 VPS 1/3 | MT4 master terminals + MT4Monitor V2 | Windows |
| **This box (new)** | **IB Gateway + IBC + copier hub** | **Windows** |
| Lightsail `52.15.101.167` | ops_hub (Docker, Caddy, backups) | Ubuntu 24.04 |

ops_hub never touches Gateway -- it reads IBKR over the Flex Web Service
(plain HTTPS, see DECISIONS D39), so it never competes for IBKR's
one-session-per-username limit. Do **not** put Gateway on the Lightsail box:
it is your live reporting surface with a public cert, and adding a broker
session widens the blast radius of every `push.ps1`.

---

## Phase 0 -- before you create the box

1. **Check whether your IBKR login has 2FA (IBKR Mobile) enabled.** This
   decides whether the box is ever truly hands-off. See "The weekly tap"
   below. Paper logins use your real username with `TradingMode=paper`, so
   2FA policy follows the real account.

   **Observed 2026-12-10 (Chris): Gateway has never asked for 2FA.** The
   Client Portal web login does; Gateway does not. The account in use is
   `DUR314653` -- a `DU` paper account, which both IBKR slaves share on
   separate client ids.

   So the likely answer is that this box CAN be hands-off seven days a
   week, and "The weekly tap" below may not apply at all. Two things keep
   it from being settled:

   - The weekly re-auth is specifically the first Gateway start after
     01:00 ET on Sunday. Gateway has only ever been started by hand here,
     so a continuously running Gateway crossing that boundary unattended
     has not been tested. The first Sunday on the VPS is the real answer.
   - 2FA policy follows the REAL account, so moving from this paper
     account to a funded live one can reintroduce it. Re-check then
     rather than assuming this carries over.

   Either way it is not a blocker: Phase 7's heartbeat is what tells you
   a login did not come back, and the tap -- if it ever appears -- is a
   push notification, not an RDP session.
2. **Pick the plan.** Windows Server itself takes ~2 GB, Gateway's JVM
   ~1.5 GB, the hub ~150 MB.
   - **4 GB / 2 vCPU minimum.**
   - **8 GB** if any MT4 slave terminal will ever run here.

   **Settled 2026-12-10 (Chris): 4 GB. No slave terminal runs here.**

   - `mt5-icm-1` is a tester and will not be used live.
   - `mt5-dwx-futures-1` already runs on a VPS of its own and has no
     future use on the production PC.
   - No MT4 is being moved, and the production PC does not need to reach
     the new box at all.

   A slave terminal does not need the hub beside it. The hub is ONE
   process: it connects OUT to each slave's bridge port and the masters
   dial IN to it. A slave box runs the `SlaveBridge` EA, not a copy of
   the copier. The only thing that must share the hub's box is IB
   Gateway, because its API socket has no authentication (see above).

   **On `mt5-dwx-futures-1`'s timeouts, corrected twice:** its adapter
   logs a POSITIONS timeout every 60s, and the reason is that **its
   terminal is closed**. It has connected through GTC from this machine
   before; the slave is paused and the terminal is kept shut while the
   PC is in use (Chris, 2026-12-10). Not a flaky adapter, and not a
   config pointing at the wrong box -- both of which were guessed here
   before asking.

   What is genuinely open for the migration is its `host`. It is
   `127.0.0.1` today, which was right while the terminal ran beside the
   hub. Once the hub is on the VPS, `host` has to name wherever that
   terminal actually runs.
3. **Region:** match ops_hub (`us-east-2`) so there is one less variable. The
   two boxes do not talk, so this is only about your own RDP latency.
4. **Optional, and not a prerequisite: a second IBKR username.**

   IBKR allows one active brokerage session per username, so opening the
   IBKR Mobile app *to trade or browse positions* with the Gateway's
   login disconnects Gateway and stops the copier. A free secondary
   username, created in Client Portal under
   Settings > User Settings > Users & Access Rights, separates them: one
   login used only by Gateway and IBC, the other on your phone.

   **UNCONFIRMED** -- taken from research Chris brought on 2026-12-10,
   not verified against Client Portal, and IBKR's rules here change.
   Confirm before relying on it.

   **If it does not pan out, the deployment still works.** Approving a
   2FA prompt is not a session: IB Key authentication and the IBKR
   Mobile trading app are different things. IBC supplies the credentials
   and the weekly login sends an IB Key push to approve with one tap --
   see "The weekly tap". What you lose without a second username is
   only the ability to browse positions on your phone while the copier
   runs; you do not lose hands-off operation, and you do not have to RDP
   in on Sundays except when the re-login fails, which Phase 7's
   heartbeat is there to tell you.

   **If you do split them, the API login keeps the market data
   subscriptions.** They attach to usernames, not accounts. The hub
   prices every limit order through `get_quote` and sizes every leg from
   `get_price_history`, so a Gateway login without data refuses signals
   it cannot price -- and that failure looks exactly like the one seen on
   2026-11-15, when IBKR's usfuture data farm went inactive mid-session
   and every later ETH signal produced no IBKR leg, the copier behaving
   correctly with no way to say why. Verify the subscriptions after
   splitting, not before.

## Phase 1 -- the instance

1. Lightsail -> **Windows Server 2022**, plan from above.
2. Attach a **static IP**. Gateway does not care, but your WireGuard peers
   and RDP allowlist do.

   **This install: `3.22.72.90`.** Written down because it was not, and a
   WireGuard peer cannot be configured without it -- ops_hub's address was
   recorded from the start and the copier's, which is the one you RDP to
   and dial the tunnel at, was not.
3. **Firewall (Lightsail networking tab): RDP (3389) from your IP only, plus
   UDP 51820 for WireGuard. Nothing else.** In particular never open 4002,
   5555, 5557, 5560 or 8000 to the internet.
4. Take a snapshot once Windows is updated and before you install anything.

## Phase 2 -- autologon (this is what makes it survive a reboot)

IBC must run under **"Run only when user is logged on"** -- the IBC user guide
strongly advises against the alternative, because Gateway then runs in a
hidden session you cannot interact with. This is the same lesson MT4Monitor
already encodes: a Java/GUI app launched without a desktop either fails to
start or starts invisible, and the API socket never opens.

So the Windows session must come back by itself after a reboot:

1. Download **Sysinternals Autologon**.
2. Set it for the account that will own the Gateway/IBC/hub tasks.
3. Reboot and confirm the desktop returns with no keystrokes.

**Security note:** Autologon stores the password as an LSA secret in the
registry. It is recoverable by anything running as admin on that box. This is
acceptable *only* because RDP is allowlisted to your IP in Phase 1. If you
widen that allowlist, revisit this.

**RDP habit that matters, and this advice has changed.** "Sign out" still
kills Gateway, so never do that. But **disconnecting is not safe either**,
which is what this document used to recommend. A Disconnected session keeps
every process running and loses its rendering desktop, and IBC supplies
credentials by typing into Gateway's login window -- so the next restart that
needs a real login cannot draw the dialog, IBC exits 1112 after 60 seconds,
and StartGateway.bat retries forever. That cost nine hours and twenty-three
minutes on 2026-12-31 and six days on 12-20. See codex L-47.

Hand the session to the physical console instead, which stays Active with a
desktop that renders:

```powershell
tscon (Get-Process -Id $PID).SessionId /dest:console
```

It disconnects you immediately -- that is the mechanism, not a failure -- and
closing the window afterwards changes nothing. **It must be run again on
every exit**, because reconnecting pulls the session back onto the RDP
listener. Do not lock the screen.

Treat this as damage reduction, not a fix: it fails the one evening it is
forgotten, and an RDP session that drops on its own defeats it. What bounds
the damage is the Gateway guard (Phase 6b), which since PR #25 measures how
long the port has been closed rather than how old the process is, and so can
see a retry loop at all.

## Phase 3 -- WireGuard

`TC_ZMQ_BIND_HOST` defaults to `*` (all interfaces), and **ZMQ has no
authentication: anyone who can reach port 5557 can inject a trade signal.**
The firewall *is* the auth. Security-group allowlisting works but fails
silently when a VPS gets a new IP -- the copier looks healthy and receives
nothing. A WireGuard mesh keeps public ingress at zero.

1. Install WireGuard on this box, each MT4 master box, and your PC.
2. Addressing (suggestion):

   | Peer | WG address |
   |---|---|
   | This box (hub) | `10.8.0.1` |
   | MT4 VPS 1 | `10.8.0.2` |
   | MT4 VPS 3 | `10.8.0.3` |
   | Your PC | `10.8.0.10` |

3. This box is the only peer needing a stable endpoint; give it
   `ListenPort = 51820` and the static IP. Masters dial out with
   `PersistentKeepalive = 25`. **Without `ListenPort`, WireGuard binds a
   random port** -- which dials out perfectly well and cannot be dialled
   into, with no error anywhere.
4. **Open UDP 51820 twice.** In Lightsail's firewall (source `0.0.0.0/0` --
   it refuses an empty source, and WireGuard's own crypto is the auth), *and*
   in Windows Firewall on this box:

   ```powershell
   New-NetFirewallRule -DisplayName 'WireGuard inbound 51820' -Direction Inbound -Protocol UDP -LocalPort 51820 -Action Allow -Profile Any
   ```

   WireGuard's WFP filter does **not** cover this. Missing it cost an hour on
   2026-12-20: both ends reported "active", the master's `sent` climbed, and
   the hub received nothing at all.
5. Admit the ZMQ ports **and the dashboard** from the mesh only:

   ```powershell
   New-NetFirewallRule -DisplayName 'GTC ZMQ from mesh' -Direction Inbound -Protocol TCP -LocalPort 5555,5557 -RemoteAddress 10.8.0.0/24 -Action Allow -Profile Any
   New-NetFirewallRule -DisplayName 'GTC hub UI (mesh only)' -Direction Inbound -Protocol TCP -LocalPort 8010 -RemoteAddress 10.8.0.0/24 -Action Allow -Profile Any
   ```

   The UI rule was missing here for the life of the box. `run.py` binds
   `0.0.0.0`, so the hub was already listening on the mesh interface and
   only the firewall stood in the way -- which presents as a dashboard that
   works perfectly over RDP and is unreachable from anywhere else, with
   nothing logged at either end.

6. **Verify with `wg show` at BOTH ends -- not ping.** Windows Server drops
   inbound ICMP by default, so a working tunnel times out exactly like a dead
   one: the ping measures the firewall, not the tunnel.

   ```powershell
   & 'C:\Program Files\WireGuard\wg.exe' show
   ```

   Each end's peer must show a `latest handshake` and non-zero transfer in
   both directions. One end's `sent` climbing while the other shows no
   endpoint and no transfer means the packets either are not arriving
   (firewall) or are arriving and being rejected -- a stale peer `PublicKey`,
   which is silent. Check each `[Peer] PublicKey` against the *other*
   machine's `interface: public key` from `wg show`, not against a value
   pasted somewhere earlier.

   Then the check that matters, from a master box:

   ```powershell
   Test-NetConnection 10.8.0.1 -Port 5555; Test-NetConnection 10.8.0.1 -Port 5557
   ```

7. **Confirm the tunnels start themselves**, on every peer:

   ```powershell
   Get-Service -Name 'WireGuardTunnel$*' | Select-Object Name, Status, StartType
   ```

   `StartType` must be `Automatic`. The UI window can be closed -- the tunnel
   runs as a service -- but a tunnel that needs a click after a reboot is the
   same failure class as missing autologon, and presents as a hub that runs
   perfectly and hears nothing.
8. **Add your phone as a peer** (`10.8.0.11`, say) if you want mobile RDP.
   Then RDP rides the VPN instead of an allowlisted public port, which is
   what lets Phase 1's firewall stay closed to 3389 from everywhere but
   the mesh. A mobile RDP client is enough to restart the hub or read the
   log; nothing on the box needs a public hostname.

9. **Reach the dashboard from your PC.** This is the step that makes the
   mesh worth having and it was skipped here until 2027-01-01: the firewall
   rule existed, and the PC peer did not, so the UI was RDP-only for the
   life of the box.

   On the PC, `winget install WireGuard.WireGuard`, then generate a key and
   write a tunnel config:

   ```
   [Interface]
   PrivateKey = <from `wg genkey`, keep it on this machine>
   Address = 10.8.0.10/32

   [Peer]
   PublicKey = <the hub's `interface: public key` from `wg show`>
   AllowedIPs = 10.8.0.0/24
   Endpoint = 3.22.72.90:51820
   PersistentKeepalive = 25
   ```

   `AllowedIPs = 10.8.0.0/24`, not `0.0.0.0/0` -- only mesh traffic should
   go down the tunnel, or the PC's whole internet routes through a Lightsail
   box.

   Install it as a service, from an **elevated** prompt, so it starts itself:

   ```powershell
   & 'C:\Program Files\WireGuard\wireguard.exe' /installtunnelservice '<path>\gtc-mesh.conf'
   ```

   Then add the PC on the hub: WireGuard app -> the tunnel -> Edit -> append
   a `[Peer]` with the PC's public key and `AllowedIPs = 10.8.0.10/32`. No
   `Endpoint` on that side; the PC dials out. It has to go in the config
   file rather than via `wg set`, because Windows WireGuard stores tunnels
   DPAPI-encrypted and a live `wg set` change is lost at the next reboot --
   the same failure class as a tunnel that needs a click.

   Saving that edit restarts the tunnel and briefly drops the masters. ZMQ
   reconnects on its own; expect a gap in `last_heartbeat_by_account` and do
   not read it as a fault.

   Verify from the PC, **not from the hub** -- `Test-NetConnection 10.8.0.1`
   run on the hub itself is a loopback check and proves nothing:

   ```powershell
   Test-NetConnection 10.8.0.1 -Port 8010 -InformationLevel Quiet
   ```

   Then `http://10.8.0.1:8010` is the dashboard, and `/status`, `/logs` and
   `/trades` are readable without RDP at all -- which matters more than
   convenience now that every RDP session is a chance to forget the
   `tscon`.

Then the master EAs point at `10.8.0.1:5555` / `:5557`, and the hub binds to
the WireGuard address only (Phase 6).

## Phase 4 -- IB Gateway

1. Install the **stable** IB Gateway build (not latest).
2. **Log in once by hand** in paper mode, so the settings directory exists.
3. Configure -> **API -> Settings**:
   - `Enable ActiveX and Socket Clients` -- **on**. Recent Gateway builds
     (10.51 seen here) drop this checkbox: the API is always on in Gateway.
     Its absence is not a fault; don't hunt for it.
   - `Socket port` -- **4002** (paper; 4001 is live)
   - `Trusted IPs` -- **`127.0.0.1`** only
   - `Read-Only API` -- **off** (the copier places orders)
   - `Download open orders on connection` -- **on**. This one matters: without
     it, `openTrades()` shows only the calling client's orders, which is
     exactly what made a live protective stop look missing earlier in this
     project. `reqAllOpenOrdersAsync()` is still the reliable read.
   - `Master API client ID` -- leave blank
4. Configure -> **Lock and Exit**:
   - **Auto restart** (not auto-logoff). Auto-logoff requires you to log in
     again by hand every day.
   - **Restart time: `03:00`** -- and read the next two paragraphs before
     typing it, because this field has been wrong here twice over.

   This setting, and IBC's `AutoRestartTime` below, are both interpreted in
   the MACHINE'S LOCAL TIME. **This VPS runs on UTC.** It was originally set
   to `17:15` meaning 17:15 ET, on the reasoning that CME's daily
   maintenance halt (gold trades 18:00-17:00 ET with a 60-minute break from
   17:00) is when there is no live session to lose. That intent was never
   achieved: `17:15` on a UTC box is **12:15 ET**, so the restart landed in
   the middle of the trading afternoon every day for the life of the box.
   On 2026-12-31 it landed there and did not come back for nine hours.
   Check `(Get-TimeZone).Id` before believing any time written here.

   The halt is also the wrong window, which is less obvious. Most MT4
   brokers roll the D1 bar at 00:00 server time, which falls inside
   17:00-18:00 ET -- so a restart that fails there costs the day's daily
   signals at the exact moment they fire (magic leading digit 1 is daily).
   What a restart wants is a time when a failure is survivable and somebody
   is awake, not a time when nothing is trading. `03:00` UTC is 22:00 EST
   and 23:00 EDT; it drifts an hour with DST because the box does not
   observe it, and both land in the evening, which is the whole point.
   Setting the VPS to Eastern would make it track, at the cost of rewriting
   every timestamp in `guard.log` and `hub.log` -- not worth it while those
   are the logs everyone reads.

   **The two settings are INDEPENDENT. Set both.** Verified 2027-01-01:
   IBC does not write Gateway's field. A fresh IBC login with `03:00` in
   its own config left Gateway's Lock and Exit value sitting on its old
   time, which would have produced two restarts a day -- one from each.
   They are also DISPLAYED differently, Gateway in 12-hour and the config
   in 24-hour, so `5:15 PM` and `17:15` are the same setting and look like
   two different ones. `03:00` in the config is `3:00 AM` in the GUI.
   Check the AM: `3:00 PM` is 15:00 UTC, which is 10am ET and worse than
   where this started.
5. Confirm the port is listening locally and **nowhere else**:

   ```
   netstat -ano | findstr :4002
   ```

   It must show `127.0.0.1:4002`, never `0.0.0.0:4002`.

   **Gateway may refuse to honour this.** On 2026-12-20, build 10.51 kept
   binding `0.0.0.0:4002` through ticking *Allow connections from localhost
   only*, OK, a clean **Close** from Gateway's own menu (it has no File ->
   Exit), and a relaunch. Don't keep chasing it -- get the same outcome from
   the OS, where it is verifiable and a Gateway profile reset cannot undo it:

   ```powershell
   New-NetFirewallRule -DisplayName 'Block inbound IBKR API except localhost' -Direction Inbound -LocalPort 4002 -Protocol TCP -Action Block -RemoteAddress Any -Profile Any
   New-NetFirewallRule -DisplayName 'Allow inbound IBKR API from localhost' -Direction Inbound -LocalPort 4002 -Protocol TCP -Action Allow -RemoteAddress 127.0.0.1 -Profile Any
   ```

   Windows evaluates Allow before Block on the same port, so the hub's
   loopback connection works and everything else is refused.

   Note also that 4002 opens only **after** the login completes, 30-60s
   after launch. Checking too early shows nothing and looks like failure --
   confirm Gateway says *connected* first. `Get-Process java* | Select-Object
   Id, StartTime` tells you whether a relaunch actually replaced the process:
   the same PID means IBC found one already running and exited, so nothing
   you changed has been applied.

## Phase 5 -- IBC

IBC supplies the credentials Gateway asks for and handles its dialogs.

1. Download IBC, install to `C:\IBC`.
2. Create `%USERPROFILE%\Documents\IBC\config.ini`:

   ```ini
   IbLoginId=<your IBKR username>
   IbPassword=<your password>
   TradingMode=paper

   ; machine-local, and this box is UTC: 03:00 here is 22:00 EST.
   ; Does NOT set Gateway's own Lock and Exit field -- set that too,
   ; to 3:00 AM, or the box restarts twice a day.
   AutoRestartTime=03:00

   ; re-initiate login if the 2FA prompt times out instead of sitting dead
   ReloginAfterSecondFactorAuthenticationTimeout=yes
   SecondFactorAuthenticationExitInterval=60
   ```

   The guide advises against passing credentials on the command line, so they
   live here. **ACL this folder to the single user** -- it is a plaintext
   password on a trading box.

3. In your copy of `StartGateway.bat`, set `TWOFA_TIMEOUT_ACTION=restart` so a
   missed 2FA prompt retries rather than parks.
4. **Task Scheduler:**
   - Trigger: **At log on** (of the autologon user)
   - Action: `C:\IBC\StartGateway.bat` with the **`/INLINE`** argument --
     without it Task Scheduler does not see IBC as running
   - **"Run only when user is logged on"** (not the "whether or not" option)
   - **"Run with highest privileges"** -- on
   - The task's user **must match** the Autologon user
5. Reboot. Gateway should come back with no input from you.

## Phase 6 -- the hub

**`scripts\bootstrap-vps.ps1` does steps 1-3 and 7-8 of this phase**, and
is idempotent, so a re-run after a failure resumes and a re-run after a
`git pull` is the upgrade path:

```
.\scripts\bootstrap-vps.ps1 -Port 8010
.\scripts\bootstrap-vps.ps1 -BindHost 10.8.0.1    # after Phase 3
```

It creates the data directories, builds the venv, installs the
requirements plus `ib_async`, writes `hub\.env` if absent (never over an
existing one), and builds the UI. It does not install Python, Node,
Gateway, IBC or WireGuard, and it does not create the scheduled task.
The steps below are still the reference for what it is doing.

Run the hub as a **scheduled task in the same session**, not a Windows
service. A service would survive the session dying -- but a dead session
means Gateway is dead too, so that independence buys nothing and costs you a
second place to look when something breaks.

1. Install **Python 3.11** (matching dev).
2. Clone the repo, then:

   ```
   py -3.11 -m venv .venv
   .venv\Scripts\pip install -r hub\requirements.txt
   .venv\Scripts\pip install ib_async
   ```

   `ib_async` is commented out of `requirements.txt` on purpose (the adapter
   lazy-imports it so non-IBKR deployments do not need it), so install it
   explicitly here.

3. `hub\.env`:

   ```
   TC_ZMQ_BIND_HOST=10.8.0.1
   TC_LOG_LEVEL=INFO
   ```

   Binding to the WireGuard address rather than `*` is the hardening step.
   Do this *after* WireGuard is up, or the bind fails at boot.

4. **Point the IBKR slave at Gateway.** Slaves live in `tradecopier.db`, not a
   config file -- edit via the UI or `POST /slaves`. The change is
   **`port: 7497` -> `4002`** (7497 is the TWS paper default; Gateway uses
   4002). `host` stays `127.0.0.1`.

5. Task Scheduler: **At log on**, same user, `.venv\Scripts\python.exe run.py`,
   working directory `hub\`. Use absolute paths -- a background task in this
   project has ignored a `cd` before.

6. The UI stays on WireGuard or an SSH tunnel, never public. Note
   `hub/app/main.py:75` hardcodes CORS to `localhost:5173`; fine through a
   tunnel, but it must become configurable before the UI gets a real hostname.

7. **Build the UI.** The hub serves `ui/dist`, which is NOT tracked, so a
   fresh clone has no UI at all:

   ```
   cd ui
   npm install
   npm run build
   ```

   Repeat after any change under `ui/src`, or the hub keeps serving the
   previous build and the change looks like it did nothing.

8. **Set the port and the data paths** in the same `hub\.env` as step 3:

   ```
   TC_HTTP_PORT=8010
   TC_DB_PATH=C:/GTC/data/tradecopier.db
   TC_LOG_DIR=C:/GTC/logs
   ```

   8010 rather than the 8000 default because the dashboard and every
   runbook step expect it. The database and log go outside the repo and
   outside any synced folder: a file copied mid-write is a known way to
   get lock stalls and corruption, and that file is the record of every
   open position. Create `C:/GTC/data` and `C:/GTC/logs` first.

9. Per slave with the roll enabled, set `contract_roll.days_before_expiry`.
   Without it the roll has no floor: if volume figures stop arriving,
   nothing rolls and the position reaches expiry. The hub logs this once
   per process when it is missing.

## Phase 6b -- the guards (nothing else restarts these)

Both scheduled tasks created so far are triggered **at boot**. That covers
a reboot and nothing else: if Gateway or the hub stops while the box stays
up, it stays stopped.

That is not hypothetical. Between 2026-12-20 and 12-28 this box lost the
copier twice. Gateway stopped serving on the 20th and never came back; the
hub retried 7,724 times into the void and then stopped itself on the 26th;
Gateway recovered at the next reboot on the 27th and the hub did not,
because nothing restarts it. Nobody knew until somebody opened an RDP
session on the 28th and happened to look.

Two guards, both idempotent, both every five minutes:

```powershell
$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-ExecutionPolicy Bypass -NonInteractive -File "C:\GTC\repo\scripts\ensure-gateway.ps1"'
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).Date
$t.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5)).Repetition
Register-ScheduledTask -TaskName 'IB Gateway guard' -Action $a -Trigger $t -RunLevel Highest -Force
```

```powershell
$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-ExecutionPolicy Bypass -NonInteractive -File "C:\GTC\repo\scripts\ensure-hub.ps1"'
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).Date
$t.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5)).Repetition
Register-ScheduledTask -TaskName 'GTC Hub guard' -Action $a -Trigger $t -RunLevel Highest -Force
```

Confirm the repetition took -- a one-shot trigger looks identical in the UI
and would be the boot-only trap again in a new costume:

```powershell
foreach ($n in 'IB Gateway guard','GTC Hub guard') {
  (Get-ScheduledTask -TaskName $n).Triggers | Select-Object @{n='Task';e={$n}}, @{n='Interval';e={$_.Repetition.Interval}}
}
```

`Interval` must read `PT5M` for both.

**Then verify by the LOG, not the task.** Both write every decision to
`C:\GTC\logs\guard.log`:

```powershell
Get-Content C:\GTC\logs\guard.log -Tail 10
```

Within five minutes it carries both lines:

    hub: answering on port 8010; nothing to do
    Gateway is serving on port 4002; nothing to do

That file is the whole point. The first version of the Gateway guard
logged nothing and defaulted to leaving a stuck Gateway alone, so it ran
every five minutes for six days deciding, correctly by its own rules, to
do nothing -- and a guard that declines to act is indistinguishable from
one that is not running. On 2026-12-31 the fixed version met the same
Gateway and reported it:

    Gateway process 12444 up 1,982.9 min without opening port 4002; stopping it
    Gateway is serving on port 4002

1,983 minutes is 33 hours.

That wording is historical. The guard now measures how long the PORT has
been closed rather than how old the process is, and says so:

    Port 4002 has been closed 1,982.9 min; stopping Gateway process 12444

The change is not cosmetic, and later the same day showed why. From
17:15 to 02:38 the same guard watched a nine-hour outage and reported
every five minutes that Gateway was `still starting, leaving it`. That
was TRUE: the daily restart needed a login dialog, the RDP session had
been left Disconnected so nothing was rendering to draw it on, IBC gave
up after 60 seconds and StartGateway.bat launched it again -- and every
retry is a new java.exe, so the newest process really was seconds old,
every time anyone asked.

Staleness asked about the process. The thing that was stuck was the
port, which no single process knows, so it is now kept in
`C:\GTC\state\gateway-guard.txt` across runs. Read the minutes in these
lines: they are the age of the OUTAGE, and they are what escalates.

The same night the guard also launched a second `StartGateway.bat`
beside the first, three times, because the only thing it checked before
launching was whether a java.exe existed -- and between IBC's retries
there is a window with none. Two launchers compete for IBKR's one
session per username. It now looks for the launcher itself, and waits
out a cooldown after a restart it has already attempted, so a start that
keeps failing cannot turn the guard into the five-minute restart loop it
exists to break.

A guard can be deployed, logging, and acting exactly as written, and
still be asking the wrong question.

**The absence of `guard.log` means the guards are not deployed**, whatever
the task list says. Both times this failed, the box was running an older
copy of the script and looked identical from outside. A fix on a branch
protects nothing; check the log, not the commit.

These guards restart things. Phase 7 tells you when they could not -- the
two are complementary, not alternatives.

## Phase 7 -- heartbeat

Nothing running on this box can report its own death. Use the pattern
MT4Monitor already uses: a scheduled task pings **healthchecks.io** on every
check, and the *absence* of pings is what alerts.

**Use a new, separate check URL for this box.** A shared one would let any
single box keep the check green for all of them.

Ping only when the box is genuinely healthy -- at minimum, Gateway's port is
listening and the hub answers `/status`. `scripts\heartbeat.ps1` does that.

1. Create a check at healthchecks.io. Period **15 minutes**, grace **10**,
   so one missed run is tolerated and two are not.

2. Put its UUID in a file **outside the repo**, beside the database and
   the logs:

   ```powershell
   Set-Content -Path C:\GTC\heartbeat-uuid.txt -Value '<uuid>' -Encoding ascii
   ```

   Not in git: anyone holding it can send pings and hold the check green
   for a box that is dead. The script also accepts `-Uuid` or
   `TC_HC_UUID`, but the FILE is what the scheduled task should use -- a
   task does not reliably inherit a user environment variable, and that
   is a quiet way to never ping.

3. Register it every ten minutes:

   ```powershell
   $a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-ExecutionPolicy Bypass -NonInteractive -File "C:\GTC\repo\scripts\heartbeat.ps1"'
   $t = New-ScheduledTaskTrigger -Once -At (Get-Date).Date
   $t.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 10)).Repetition
   Register-ScheduledTask -TaskName 'GTC heartbeat' -Action $a -Trigger $t -RunLevel Highest -Force
   ```

4. Prove it, by the log and by the check going green:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\GTC\repo\scripts\heartbeat.ps1
   Get-Content C:\GTC\logs\guard.log -Tail 3
   ```

   `healthy; pinged` and a green check. `NO CHECK CONFIGURED` means step 2
   did not take, and nothing is being reported.

**It reports two different failures differently, on purpose.** A box that
is gone sends nothing, and the missing ping is the alarm -- which is why a
ping must never be sent on a path that has not actually verified health. A
box that is alive with a broken copier posts `/fail` with the reason, so
the alert arrives immediately instead of after the grace period, and says
which of the two died.

Target **Windows PowerShell 5.1** -- that is what the Lightsail Windows
images ship, and PS7-only syntax has silently broken restart tracking in this
fleet before.

**The port above was 8000 until 2026-12-10.** `hub/.env` sets
`TC_HTTP_PORT=8010`, so the check would have failed on a correctly
running hub -- and a heartbeat that cannot go green is worse than none,
because the alert it raises is about itself.

**`-UseBasicParsing` was missing until 2026-12-18**, found on the first
real VPS. Without it, `Invoke-WebRequest` on Windows Server tries to use
the Internet Explorer engine and asks:

    Security Warning: Script Execution Risk
    Do you want to continue? [Y] Yes [A] Yes to All [N] No ...

A scheduled task is non-interactive, so nothing answers it -- the check
never returns true, the ping never fires, and healthchecks.io reports a
dead box that is running perfectly. The same failure as the wrong port,
by a different route, in the same four lines.

## Phase 8 -- verification

Do these in order, and do not skip 4.

1. `netstat -ano | findstr :4002` -> bound to `127.0.0.1` only.
2. Hub `/status` -> `ibkr-paper-1` connected.
3. Open one small GC trade on a master. Confirm it reaches the IBKR leg with
   a protective stop, read back via `reqAllOpenOrdersAsync()`.
4. **Reboot the box with a position open.** Confirm: desktop returns,
   Gateway returns, hub returns, and the position is still tracked (the
   `engine_positions` store plus `restore_position()` should rebuild it).
   This is the test that actually proves the deployment.
5. Let it sit through one 03:00 UTC auto-restart. The hub log should show
   `slave_disconnected`, one or more failed recovery attempts while Gateway
   is still coming up, then `slave_session_recovered`. Confirm it still
   places orders afterward.

   **Partial evidence, 2026-12-10 (Chris): Gateway has been auto-restarting
   daily as expected** on the production PC. That covers Gateway's own
   half. What is still unproven is the hub's half across that restart --
   the `slave_disconnected` -> `slave_session_recovered` sequence, and
   that it places orders afterward -- and all of it on the VPS rather
   than beside a desktop someone is using.
6. Snapshot the instance.

---

## The weekly tap

Auto-restart avoids the *daily* login, but it does not avoid the weekly one.
The IBC guide's rule: *authentication is only required the first time during
the week that TWS or Gateway run after 01:00 ET on Sunday.* Session
credentials expire then and Gateway must be fully shut down at some point on
Sunday.

IBC supplies username and password automatically. **If your account has IBKR
Mobile 2FA enabled, that weekly login needs one manual acknowledgement on
your phone, inside a ~3-minute window.** That is one tap per week and it
cannot be automated away through IBC.

Community reports also note the post-restart re-login is not perfectly
reliable -- rejected token re-logins and password-entry timeouts both show up
in IBC/controller issue trackers. Expect to need the Phase 7 heartbeat to
tell you, rather than assuming success.

---

## Session recovery: how the daily restart is handled

Gateway's daily restart kills the hub's IBKR session, and nothing in
`ib_async` rebuilds it. `SlaveWatchdog` now does.

**Which adapters.** `BrokerAdapter.requires_session_recovery` is `False` by
default and `True` only on `IBKRAdapter`. MT4 rebuilds its REQ socket on
timeout and Schwab is stateless HTTP, so neither gains a recovery loop and
both behave exactly as before.

**What recovery does.** It re-runs the slave's whole startup path --
**connect -> `reconcile_slave()` -> `restore()`** -- not a bare reconnect.
The order matters: reconcile marks registry rows CLOSED (and drops their
`position_store` entries) for anything the broker no longer holds, so restore
rebuilds only what is genuinely still open. A position stopped out while the
session was down would otherwise return as live state, and the trailing
monitor would place a stop for something the broker doesn't hold -- which on
a flat account opens a position rather than protecting one.

**Schedule.** 5s doubling to a 60s ceiling (`TC_SESSION_RECOVERY_*`). The
first attempt waits, because Gateway takes a minute or two to come back and
an immediate retry only burns an attempt.

**`session_recovery_max_attempts` is when you get told, not when it stops.**
After 8 failures it fires `slave_recovery_failed` once, then keeps retrying
at the 60s ceiling. Stopping at the cap would strand the hub through any
outage longer than the schedule -- the weekly Sunday 2FA login, which can sit
unacknowledged for hours.

**Events**, so alerting can tell routine from real:

| Event | Meaning |
|---|---|
| `slave_disconnected` | Fires on every scheduled restart. Routine -- do not alert on it. |
| `slave_session_recovered` | Back up, with the attempt count. |
| `slave_recovery_failed` | Once, after the cap. Needs you. |
| `signal_refused` | A signal arrived while the session was down. |

**Signals during the outage are refused, not queued.** OPEN and MODIFY are
dropped -- a trade signal is only valid near the moment it fired, and filling
an OPEN five minutes late at a different price is worse than missing it.

**A refused CLOSE is the one case that needs you.** It is dropped too (it
cannot be executed with a dead session, and replaying it later is unsafe: on
a netting account a close fired against a position someone already flattened
by hand would *open a reverse position*), so it raises a `close_refused`
notification instead. Recovery's reconcile pass cannot find this drift -- the
registry still says OPEN and the broker agrees, because nothing recorded the
master's exit. Treat that alert as "check both accounts by hand."

### Verified 2026-10-30

- 194 hub tests pass (182 before), 12 new in `tests/test_session_recovery.py`.
- Against real Gateway on 4002: one adapter instance, `disconnect()` then
  `connect()` immediately with the **same clientId**, no "client id already
  in use", and `get_account_summary()` worked straight after.
- **Proven live, 2027-01-01:** a Gateway auto-restart end to end -- new
  java PID at 17:16 VPS-local, port 4002 back before the guard's 17:30
  check, and nothing whatsoever in the IBC log. The DAILY restart
  re-authenticates from a stored token: IBC is not involved and no login
  dialog is drawn, which is why it survives a box with no rendering
  desktop and why most days look fine.
- **Still not proven:** the WEEKLY re-login, when IBKR expires that token
  and Gateway must draw a real login dialog. That is the restart that
  needs a desktop, the one that failed on 2026-12-20 and 2026-12-31, and
  it comes round only about once in seven days.

### Related fix

`AutonomousCopyEngine._monitor_loop()` now skips a pass while the session is
down. It previously called the adapter regardless, which raised
`AssertionError` ("adapter not connected") -- not an `AdapterError`, so it
escaped the loop's handlers and **ended the monitor task for the life of the
process**, taking every position's trailing stop with it, silently, and not
returning when the session did. Its per-position and roll handlers also catch
`Exception` now, so one bad position cannot cost the others their stops.
