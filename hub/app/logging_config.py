import logging
import logging.handlers
import sys

from app.config import settings


class AppOnlyFilter(logging.Filter):
    """Restricts a handler to our own code's log records -- third-party
    library noise (httpx's per-request INFO lines, etc.) still goes to the
    console/file handlers for troubleshooting, but doesn't get persisted.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name == "app" or record.name.startswith("app.")


class CollapseRepeatsFilter(logging.Filter):
    """Lets a third-party library say a thing once, then stops repeating it.

    Our own code handles its own repetition explicitly -- the watchdog and
    StartupRetry log once per REASON and say something meaningful when the
    reason changes -- but a library cannot, because it does not know it is
    inside a retry loop.

    `ib_async` logs two ERRORs and two INFOs per connection attempt, so a
    Gateway that is simply not running writes about ten lines a minute for
    as long as the outage lasts. `hub.log` rotates at 5 MB, so that flood
    does not fill the disk; what it does is evict the history you need to
    diagnose the outage, which is worse.

    Identical messages are dropped for `every` seconds and then allowed
    through again, so the evidence that an outage is ONGOING survives
    while the repetition does not. Keyed on the formatted message, so a
    change -- a different error, a different port -- is never suppressed.

    One instance per handler: the filter records that it has seen a
    message, so sharing an instance between two handlers would let the
    first handler suppress the second.
    """

    def __init__(self, loggers: tuple, every: float = 600.0) -> None:
        super().__init__()
        self._loggers = loggers
        self._every = every
        self._seen: dict = {}

    def _ours(self, name: str) -> bool:
        for prefix in self._loggers:
            if name == prefix or name.startswith(prefix + "."):
                return True
        return False

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._ours(record.name):
            return True

        key = (record.name, record.getMessage())
        last = self._seen.get(key)
        if last is not None and record.created - last < self._every:
            return False

        self._seen[key] = record.created
        # Bounded: an outage cycles a handful of messages, but a long run
        # should not accumulate every distinct line the library ever wrote.
        if len(self._seen) > 256:
            cutoff = record.created - (self._every * 2)
            self._seen = {k: t for k, t in self._seen.items() if t >= cutoff}
        return True


class SQLiteLogHandler(logging.Handler):
    """Persists log records into the `logs` table for the Settings -> Logs
    UI. Never raises -- a log call must never be able to crash the caller,
    and the table may not exist yet on the very first few startup lines
    (this handler is wired up before init_db() runs).
    """

    def emit(self, record: logging.LogRecord) -> None:
        from app.db import insert_log  # deferred: avoids a circular import at module load time

        try:
            insert_log(record.created, record.levelname, record.name, self.format(record))
        except Exception:
            pass


def setup_logging() -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(settings.log_level)
    root.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    # Libraries that log inside our retry loops and cannot know it.
    noisy = ("ib_async",)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    console.addFilter(CollapseRepeatsFilter(noisy))
    root.addHandler(console)

    file_handler = logging.handlers.RotatingFileHandler(
        settings.log_dir / "hub.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(CollapseRepeatsFilter(noisy))
    root.addHandler(file_handler)

    db_handler = SQLiteLogHandler()
    db_handler.setFormatter(logging.Formatter("%(message)s"))
    db_handler.setLevel(logging.INFO)
    db_handler.addFilter(AppOnlyFilter())
    root.addHandler(db_handler)
