import asyncio
import logging
from typing import Awaitable, Callable, Optional, Tuple, Type, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    retries: int,
    base_delay: float,
    retryable: Tuple[Type[Exception], ...],
    on_retry: Optional[Callable[[int, Exception], None]] = None,
) -> T:
    """Calls `fn()`, retrying with exponential backoff (base_delay * 2**n) on
    any of `retryable` exception types. Anything else propagates immediately
    -- e.g. a broker rejecting an order outright isn't something a retry
    fixes. After `retries` attempts have failed, the last exception raises.

    THE ATTEMPTS ARE DEBUG, NOT WARNING. They were a WARNING each, so a
    slave whose terminal is simply shut wrote three of these every forty
    seconds for as long as it stayed shut. Seen on the first VPS, where
    mt5-icm-1 pointed at a loopback port with nothing behind it:

        retry 1/3 after AdapterTimeoutError: ... (sleeping 0.5s)
        retry 2/3 after AdapterTimeoutError: ... (sleeping 1.0s)
        retry 3/3 after AdapterTimeoutError: ... (sleeping 2.0s)

    An attempt in the middle of a sequence is mechanism, not news. Both
    ENDS of it are news and both are still said: a failure raises and the
    caller reports it -- MT4Adapter says it once per reason rather than
    once per poll -- and a RECOVERY is logged here at WARNING, because
    "it retried and then worked" is the one outcome no caller can see. A
    silent recovery would hide a broker failing half its calls.
    """
    attempt = 0
    while True:
        try:
            result = await fn()
            if attempt:
                # The one outcome nobody else can see. A silent recovery
                # would hide a broker failing half its calls.
                logger.warning(
                    "succeeded on attempt %d of %d after %s",
                    attempt + 1, retries + 1, last.__class__.__name__)
            return result
        except retryable as exc:
            last = exc
            attempt += 1
            if attempt > retries:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            if on_retry:
                on_retry(attempt, exc)
            logger.debug(
                "retry %d/%d after %s: %s (sleeping %.1fs)",
                attempt, retries, exc.__class__.__name__, exc, delay,
            )
            await asyncio.sleep(delay)
