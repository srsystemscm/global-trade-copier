from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

HUB_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    http_port: int = 8000
    zmq_sub_port: int = 5555
    zmq_pull_port: int = 5557
    zmq_bind_host: str = "*"

    db_path: Path = HUB_ROOT / "data" / "tradecopier.db"
    log_dir: Path = HUB_ROOT / "logs"
    log_level: str = "INFO"

    # window used by the Signal Bus to forget old ticket+ts keys for dedup
    dedup_window_seconds: int = 600

    # Schwab OAuth2 + REST -- base URLs are overridable so tests can point
    # them at scripts/simulate_schwab.py instead of the real API.
    schwab_client_id: str = ""
    schwab_client_secret: str = ""
    schwab_redirect_uri: str = "https://127.0.0.1:8000/schwab/callback"
    schwab_auth_base: str = "https://api.schwabapi.com/v1/oauth"
    schwab_api_base: str = "https://api.schwabapi.com/trader/v1"
    schwab_market_base: str = "https://api.schwabapi.com/marketdata/v1"

    # Phase 5 hardening
    adapter_max_retries: int = 3
    adapter_retry_base_delay: float = 0.5

    watchdog_poll_interval_seconds: float = 15.0
    watchdog_stale_heartbeat_seconds: float = 30.0
    drawdown_alert_pct: float = 0.05

    # Broker session recovery, for adapters with requires_session_recovery.
    # IB Gateway force-restarts once a day and takes a minute or two to come
    # back, so the schedule has to outlast that -- otherwise every scheduled
    # restart reports as an outage. 5s doubling to a 60s ceiling over 8
    # attempts spans ~5 minutes.
    # A slave whose broker was not up when the hub started is retried on
    # this interval, forever, until it connects. Not bounded: giving up
    # means running blind on that account until somebody notices and
    # restarts the hub, and the whole point is that nobody is watching at
    # boot. 0 disables the retry and restores the old behaviour.
    startup_retry_seconds: float = 60.0

    session_recovery_max_attempts: int = 8
    session_recovery_base_delay: float = 5.0
    session_recovery_max_delay: float = 60.0

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""

    # IBKR Flex Web Service, for the independent statement of record that
    # live positions get reconciled against. Empty means "not configured",
    # which is a normal state -- the hub runs fine without it.
    #
    # These must be DECLARED, not merely present in .env: Settings forbids
    # extra inputs, so an undeclared TC_* key in .env stops the hub from
    # starting at all, and does it on the next restart rather than when the
    # key was added.
    flex_token: str = ""
    flex_query_id: str = ""

    # How often to fetch the statement and reconcile against it. Daily,
    # because that is as often as there is anything new: a statement
    # reports from completed statement days, so a second fetch the same day
    # returns the same file. The token is rate limited (Flex error 1018),
    # so this is a schedule and not a poll.
    flex_poll_interval_seconds: float = 86_400.0
    # Startup is busy -- adapters connecting, positions restoring, preflight
    # resolving every route target -- and a Flex fetch can sit waiting on
    # IBKR generating the report. It can wait a minute.
    flex_initial_delay_seconds: float = 60.0
    flex_retry_base_seconds: float = 300.0

    model_config = SettingsConfigDict(env_prefix="TC_", env_file=".env")


settings = Settings()
