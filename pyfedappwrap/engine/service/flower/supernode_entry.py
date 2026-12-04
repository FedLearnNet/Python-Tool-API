"""Runs Flower's own `flower-supernode` entry point and makes sure the process ends with it.

Flower 1.44's SuperNode runs its runtime HTTP API in a non-daemon thread that only Flower's exit
handlers stop - and those only run on a signal or a deliberate `flwr_exit`. When the SuperNode's
main loop instead ends on an exception (it lost the SuperLink: retries exhausted, or a TLS error,
which Flower doesn't retry at all - e.g. a proxy that still accepts connections for a SuperLink
that is gone), the process keeps running forever. This wrapper calls the same function the
`flower-supernode` console script does, and when it returns or raises, prints one line saying
how it ended (`LOST_SUPERLINK_MARKER` or `CRASHED_MARKER`), runs Flower's exit handlers and exits.

Usage: `python -m pyfedappwrap.engine.service.flower.supernode_entry <flower-supernode args>`.
"""
from __future__ import annotations

import os
import ssl
import sys

LOST_SUPERLINK_MARKER = "pyfedappwrap: flower-supernode lost the SuperLink"
CRASHED_MARKER = "pyfedappwrap: flower-supernode crashed"
# Exit codes of this wrapper when the SuperNode's main loop raised (Flower's own exits keep theirs).
LOST_SUPERLINK_EXIT_CODE = 3
CRASHED_EXIT_CODE = 4


def is_connection_loss(exc: BaseException) -> bool:
    """The SuperLink went away or can't be reached any more - as opposed to a crash of the
    SuperNode itself."""
    try:
        import httpx  # pylint: disable=import-outside-toplevel - Flower's own HTTP client
        transport_errors: tuple[type[BaseException], ...] = (httpx.TransportError,)
    except ImportError:  # pragma: no cover - Flower 1.44 always ships httpx
        transport_errors = ()
    return isinstance(exc, (*transport_errors, ConnectionError, ssl.SSLError))


def _run_flower_exit_handlers() -> None:
    try:
        from flwr.supercore.exit.exit_handler import (  # pylint: disable=import-outside-toplevel
            trigger_exit_handlers,
        )
    except ImportError:  # pragma: no cover - only with a Flower that moved them
        return
    trigger_exit_handlers(run_before_force_exit=True)
    trigger_exit_handlers(run_before_force_exit=False)


def main() -> None:
    from flwr.supernode.cli import flower_supernode  # pylint: disable=import-outside-toplevel

    sys.argv[0] = "flower-supernode"
    try:
        flower_supernode()
        # Its main loop only ends once it can't reach the SuperLink any more: Flower 1.44 logs
        # the connection error ("[Errno 111] Connection refused") and returns (seen with real
        # Flower after "Giving up reconnection"). Per-message ClientApp failures don't end it.
        print(f"{LOST_SUPERLINK_MARKER}: its main loop ended", flush=True)
        code = LOST_SUPERLINK_EXIT_CODE
    except SystemExit:
        raise  # flwr_exit/a signal: Flower already ran its exit handlers and exits by itself
    except BaseException as exc:  # pylint: disable=broad-exception-caught
        lost = is_connection_loss(exc)
        marker = LOST_SUPERLINK_MARKER if lost else CRASHED_MARKER
        print(f"{marker}: {type(exc).__name__}: {exc}", flush=True)
        code = LOST_SUPERLINK_EXIT_CODE if lost else CRASHED_EXIT_CODE
    try:
        _run_flower_exit_handlers()
    finally:
        sys.stdout.flush()
        os._exit(code)  # the non-daemon thread would otherwise keep the process alive


if __name__ == "__main__":
    main()
