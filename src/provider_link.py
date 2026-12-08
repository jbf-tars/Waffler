"""The connection to a provider, opened while the person is still speaking.

A request to Groq or OpenAI begins by connecting: the name looked up, a TCP
connection, a TLS handshake. The SDK clients keep a connection for five seconds
after a request (httpx's default), so a dictation that came after any longer
pause paid for a new connection after the key came up: about 0.1 s on a good
line, 0.3 s or more through a VPN, once for speech to text and once more for the
clean-up (the dictation audit, December 2026, "Where the time goes").

Now (round two of the audit):

  * At key-down the app asks the speech client and the clean-up client to
    connect (``warm``): one small authenticated GET of the model's description,
    through the very client the dictation uses, so the connection it opens is
    in that client's pool when the key comes up. Any answer will do (even a
    404 leaves the connection open); a failure costs nothing but the attempt.
  * The clients keep an idle connection ``KEEPALIVE_S`` instead of five
    seconds (``client_kwargs``), so it is still open when a take of ordinary
    length ends; a long take connects again every ``WARM_EVERY_S``.
  * ``WarmGate`` keeps it to one attempt per provider every ``WARM_MIN_GAP_S``,
    so pressing the key repeatedly is not a stream of requests.

The request carries the same key to the same provider the dictation's audio is
about to go to, and no words; nothing is logged but the provider's name.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

# An idle connection is kept this long (httpx's own default is 5 s). Well
# under the providers' own idle limits, so it is rarely found closed.
KEEPALIVE_S = 20.0
# The connecting request gives up after this: it must never be the slow part.
WARM_TIMEOUT_S = 3.0
# One attempt per provider in this long, however often the key is pressed.
WARM_MIN_GAP_S = 2.0
# A take longer than KEEPALIVE_S connects again this often.
WARM_EVERY_S = 15.0


def http_client(sdk):
    """An httpx client for an SDK client of ``sdk`` (the ``groq`` or
    ``openai`` module), made as the SDK makes its own (its limits, timeout and
    redirects) except that an idle connection is kept ``KEEPALIVE_S``. None
    when it cannot be made: the SDK then makes its own, as before."""
    try:
        import httpx
        maker = getattr(sdk, "DefaultHttpxClient", None)
        if maker is None:
            return None
        return maker(limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                         keepalive_expiry=KEEPALIVE_S))
    except Exception:
        return None


def client_kwargs(sdk) -> dict:
    """``{"http_client": ...}`` for an SDK client's constructor, or ``{}``."""
    client = http_client(sdk)
    return {"http_client": client} if client is not None else {}


def warm(client, model: str, timeout: float = WARM_TIMEOUT_S) -> bool:
    """Open a connection through ``client`` (an SDK client) for the request
    that follows: GET the description of ``model``. True when the provider
    answered at all, whatever the status. Never raises."""
    try:
        quick = client.with_options(timeout=timeout, max_retries=0)
        quick.models.retrieve(model)
        return True
    except Exception as e:
        return isinstance(getattr(e, "status_code", None), int)


class WarmGate:
    """One connecting attempt per provider every ``WARM_MIN_GAP_S``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._last = {}

    def due(self, name: str) -> bool:
        """May ``name`` be connected now? Saying yes counts as the attempt."""
        now = self._clock()
        with self._lock:
            last: Optional[float] = self._last.get(name)
            if last is not None and now - last < WARM_MIN_GAP_S:
                return False
            self._last[name] = now
            return True
