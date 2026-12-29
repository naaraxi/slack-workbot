"""Restart WorkBot when its Slack connection is stuck.

Socket Mode can end up in a loop where every new connection breaks within
milliseconds and is replaced about 10 seconds later. The SDK never gets out of
it, but a fresh process does. Check-in DMs still go out meanwhile (they use the
Web API), so the bot looks alive while every button is dead.

This thread ends the process when no connection has held for a while. Docker's
restart policy (`restart: unless-stopped`) then starts a new one.
"""

import logging
import os
import threading
import time

logger = logging.getLogger("workbot")

# Seconds without a stable connection before the process exits. 0 = off.
TIMEOUT = int(os.environ.get("WORKBOT_WATCHDOG_SECONDS", "300"))
# Must stay above the SDK's 10 s reconnect cycle, see _watch().
CHECK_SECONDS = 15


def _exit():
    # os._exit, because sys.exit in a thread only ends that thread. It skips the
    # normal cleanup, so flush the log lines that explain the restart first.
    logging.shutdown()
    os._exit(1)


def _watch(client, timeout, check_seconds, on_stuck):
    last_ok = time.monotonic()
    previous = None
    while True:
        time.sleep(check_seconds)
        # A stuck client is "connected" for a moment in every cycle, so one look
        # is not enough. Only the same session seen twice in a row counts.
        session = client.session_id() if client.is_connected() else None
        if session is not None and session == previous:
            last_ok = time.monotonic()
        previous = session

        down = time.monotonic() - last_ok
        if down >= timeout:
            logger.error("No stable Slack connection for %d s, exiting so Docker restarts WorkBot", down)
            on_stuck()
            return


def start(client):
    """Watch a Socket Mode client from a background thread."""
    if TIMEOUT <= 0:
        logger.info("Connection watchdog is off")
        return
    threading.Thread(target=_watch, args=(client, TIMEOUT, CHECK_SECONDS, _exit),
                     name="watchdog", daemon=True).start()
    logger.info("Connection watchdog started (exit after %s s without a stable connection)", TIMEOUT)
