# Global Trade Copier — where things are

Written because the same four facts get re-derived every session. If one
of these changes, change it here.

## The hub

**http://127.0.0.1:8010** — the dashboard and the API, same port.

**It is 8010, not 8000.** `hub/app/config.py` defaults to 8000 and
`hub/.env` overrides it with `TC_HTTP_PORT=8010`. Every doc that says
8000 is describing the default, not this install. The override exists
because the port used to be set only in the launching shell, so a
restart silently moved the hub back to 8000 and the dashboard lost it.

| endpoint | |
| --- | --- |
| `/` | the UI: Dashboard / Copier / Settings |
| `/status` | master heartbeat, bridge version, every slave's state |
| `/trades` | recent signals with each slave's copy of them |
| `/logs` | the LIVE hub log — better than reading the file |
| `/health` | uptime |

## Two things are called "hub". Only one of them is this.

| name | what it is | where |
| --- | --- | --- |
| **the hub** / GTC | THIS repo's copier process -- `hub/run.py`, port 8010 | wherever the copier runs |
| **ops_hub** | the monitoring and reporting hub: Ubuntu, Docker, Caddy | Lightsail `52.15.101.167` |

GTC's own main process lives in the `hub/` directory, so "the hub" and
"GTC" are the same thing. There is no second component to install beside
it.

GTC only **pushes** to ops_hub -- `copier_id: gtc-vps2`, posting to
`srsystems.duckdns.org/api/v1/ingest/copier` every 15s. Nothing calls
back. ops_hub reads IBKR separately over the Flex Web Service, so it
never competes for IBKR's one-session-per-username limit, and IB Gateway
must never be installed there: it is a public reporting surface.

## The live files are NOT in this repo

`hub/.env` points them out of the synced folder, deliberately: OneDrive
copying a file mid-write is a known way to get lock stalls and
corruption, and that file is the record of every open position.

| | |
| --- | --- |
| database | `C:/GTC/data/tradecopier.db` |
| logs | `C:/GTC/logs/hub.log` |

`hub/data/` and `hub/logs/` in this repo are **stale leftovers**. They
look current and are months old; reading them has produced wrong
diagnoses more than once.

## Starting it

```powershell
powershell -ExecutionPolicy Bypass -File "scripts\restart-copier.ps1"
```

Stops whatever holds the port (by PORT, not by process name — several
python.exe are usually running) and starts the hub DETACHED, so it does
not die with the window. "Started" means `/health` answered, not that a
process exists.

**Open IB Gateway first** where IBKR slaves matter. The hub survives a
closed Gateway and retries every 60s (`startup_retry_seconds`), but
starting in the right order skips the wait.

## The UI is built output

The hub serves `ui/dist`, which is **not tracked**. After any change
under `ui/src`:

```powershell
cd ui; npm run build
```

Without it the hub keeps serving the last build, and a UI change looks
like it did nothing. This also means a new machine needs the build run
there.

## Standing constraints

- **Never commit `hub/config/hub_reporter.json`.** It is the live
  config with `enabled: true`, and it is the sole cause of
  `test_the_shipped_config_is_off` failing. A green suite is
  "1 failed, N passed" with that one failure. Do not "fix" it.
- **Never run engine code outside pytest.** `hub/tests/conftest.py`
  isolates the database with an autouse fixture; a script run directly
  loads the real `.env` and writes to the live database. See codex L-43.
- `PATCH /slaves/{id}` replaces `config_json` **wholesale** — every
  config edit is read-modify-write or it drops keys.

## What a new machine needs that git does not carry

A clone is not a deployment. There is no installer or bundle; five
things are deliberately outside git and one of them is the whole
configuration.

1. **`hub/.env`** -- gitignored (`.env*`, with `!.env.example`), because
   it holds credentials. Copy `hub/.env.example` and set at least
   `TC_HTTP_PORT`, `TC_DB_PATH`, `TC_LOG_DIR`.
2. **`ui/dist`** -- gitignored built output. `cd ui; npm install; npm run
   build`, or the hub serves no UI at all.
3. **`C:/GTC/data` and `C:/GTC/logs`** -- create them first; nothing
   creates them for you.
4. **The reporter key** -- `hub/config/hub_reporter.json` IS tracked and
   ships with `enabled: false`. Supply the key through the environment as
   `ODH_COPIER_KEY` rather than editing the file, or the local edit
   becomes a thing that must never be committed (it already is one here).
   Without it nothing reaches ops_hub and the copier never appears there.
5. **`TC_FLEX_TOKEN` and `TC_FLEX_QUERY_ID`** -- the daily reconciliation
   against IBKR's own end-of-day statement. These are in this machine's
   `.env` and were missed on the first VPS, so it ran for an hour with no
   independent record to check the registry against. The only sign is one
   INFO line at startup:

       Flex is not configured, so there is no independent record to
       reconcile against
6. **THE SLAVES.** This is the one that surprises. Slave rows live in
   `tradecopier.db` -- their routes, `magic_filter`, `risk_scale_by_magic`,
   `netting`, `contract_roll`, sizing -- and that database is at
   `C:/GTC/data`, outside the repo. `hub/config/slaves.json` is tracked
   but it is a FIRST-RUN SEED holding demo rows (`mt4-demo-1`,
   `schwab-demo-1`, `ibkr-paper-1`), not the live configuration.

   So a fresh machine starts with demo slaves and none of the real
   routing. Either copy `tradecopier.db` across, or rebuild every slave
   through the UI -- which means re-entering ten to twenty routes per
   slave by hand.

   Copying it also carries `engine_positions` and `slave_trades`, the
   record of what is open. **Two hubs must never manage the same
   positions**, so a cutover means the old one stopped before the new one
   starts, not both running while it is checked.

## The rest of the stack

| | |
| --- | --- |
| research registry | `C:/Users/c_mie/Downloads/research_registry` |
| Portfolio Manager | `C:/Users/c_mie/Downloads/portfolio_manager` |
| SRS codex (canon) | `C:/Users/c_mie/srs-codex` — read its CLAUDE.md first |
| signal master terminal | MetaQuotes terminal `7078BF639ED0A1CCBB8F77F47D315D2F` |

Codex pages worth reading before design work here: `X-10` (this
component), `A-21`, `A-22`, `A-24`, `A-25`, `A-27`, `A-28`, and the
`L-3x`/`L-4x` lessons, several of which came from this repo.
