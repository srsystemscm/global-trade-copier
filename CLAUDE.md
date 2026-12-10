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
