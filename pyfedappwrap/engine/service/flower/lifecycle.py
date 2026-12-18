"""Drives one Flower-tagged federated run: starts the right OS process for this attempt's role
(SuperLink for the platform's own aggregator attempt, SuperNode for a clinic's participant
attempt - the same AGGREGATOR/CLIENT distinction FL-Net's own path already uses), and for the
aggregator, drives `flwr run`/`flwr list` to completion and reports status back through the
`FederatedStatusReporter`.

A SuperNode has no API to ask "is my current run done". The platform tells the clinic's app
instead: once its aggregator finished, a FLOWER_RUN_ENDED message ends the SuperNode
(`end_client_run`). A SuperNode that loses the SuperLink without that message failed. Flower
1.44's SuperNode would hang after losing the SuperLink instead of exiting, so it runs through
`supernode_entry`, which ends the process and says how it ended.
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from pyfedappwrap.engine.config.system_config import system_settings
from pyfedappwrap.engine.service.flower.cli import (
    FlowerCli,
    FlowerCliError,
    is_already_registered,
    status_is_finished,
    status_is_successful,
)
from pyfedappwrap.engine.service.flower.federation_config import ensure_local_federation
from pyfedappwrap.engine.service.flower.process import (
    FlowerProcessError,
    FlowerProcessSupervisor,
    console_line,
    console_print,
)
from pyfedappwrap.engine.service.flower.supernode_entry import (
    CRASHED_MARKER as SUPERNODE_CRASHED_MARKER,
    LOST_SUPERLINK_MARKER as SUPERNODE_LOST_SUPERLINK_MARKER,
)
from pyfedappwrap.learning.federated.flower_app import FlowerApp

DEFAULT_SUPERLINK_PORT = 8000
DEFAULT_POLL_INTERVAL_SECONDS = 3.0
# How long a freshly started SuperLink may take to accept connections.
SUPERLINK_STARTUP_TIMEOUT_SECONDS = 60.0
# How many `flwr list` calls in a row may fail (a timeout under load, a moment where the
# SuperLink doesn't answer) before the run counts as failed. The SuperLink process dying ends the
# run at once regardless - `check_alive` runs before every call.
MAX_CONSECUTIVE_STATUS_ERRORS = 5
# How long a SuperNode keeps trying to (re)connect before it exits (`--max-wait-time`) - covers
# the aggregator's SuperLink still starting up.
SUPERNODE_RECONNECT_TIMEOUT_SECONDS = 120
# How long after losing the SuperLink the platform's FLOWER_RUN_ENDED may still arrive.
RUN_ENDED_GRACE_SECONDS = 60.0
# SuperNode log lines (Flower 1.44): it joined the SuperLink / it stopped trying to reach it.
SUPERNODE_JOINED_MARKER = "SuperNode ID:"
SUPERNODE_GAVE_UP_MARKER = "Giving up reconnection"
# Starts the SuperNode through our wrapper instead of the `flower-supernode` script.
SUPERNODE_LAUNCHER = (sys.executable, "-m", "pyfedappwrap.engine.service.flower.supernode_entry")
# Lines after which the SuperNode is done, though it may still be shutting down.
SUPERNODE_ENDED_MARKERS = (SUPERNODE_GAVE_UP_MARKER, SUPERNODE_LOST_SUPERLINK_MARKER,
                           SUPERNODE_CRASHED_MARKER)
# How often `wait_until_client_done` checks the SuperNode, and how long after it ended it may
# still take to exit by itself before we stop it.
SUPERNODE_POLL_INTERVAL_SECONDS = 1.0
SUPERNODE_EXIT_GRACE_SECONDS = 5.0
# Console log prefixes: our own milestones, and the ServerApp's log fetched after the run.
CONSOLE_SOURCE = "flower"
SERVER_APP_CONSOLE_SOURCE = "ServerApp"


class FlowerRunLifecycle:
    def __init__(self, flower_app: FlowerApp, *, cli: Optional[FlowerCli] = None):
        self.flower_app = flower_app
        self.cli = cli or FlowerCli()
        self._supervisor: Optional[FlowerProcessSupervisor] = None
        # Aggregator only: set once the SuperLink is up and the local federation entry points at
        # it, so `register_supernode` (called from the websocket thread) knows it can reach it.
        self._federation: Optional[str] = None
        self._supernode_auth = False
        self._registered_keys: set[str] = set()
        self._register_lock = threading.Lock()
        self._saved_model_path: Optional[Path] = None
        self._stopped = False
        # Client only: set when the platform reports that its aggregator finished the run.
        self._run_ended = threading.Event()

    def run_as_aggregator(
            self,
            *,
            port: int = DEFAULT_SUPERLINK_PORT,
            enable_supernode_auth: Optional[bool] = None,
            ssl_certfile: Optional[Path] = None,
            ssl_keyfile: Optional[Path] = None,
            ssl_ca_certfile: Optional[Path] = None,
            poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
            report_running: Optional[callable] = None,
    ) -> tuple[bool, Optional[str]]:
        """Starts the SuperLink, submits the run, polls until Flower reports it finished.
        Returns (success, error_message). Blocks the calling thread until the run is done or the
        SuperLink process dies - callers run this on their own worker thread, same as FL-Net's
        own `_run_federated`.

        A run Flower reports as `finished:completed` still only counts as a success if the app's
        declared `model_file` was written during it (see `FlowerApp`); `saved_model_path()`
        then gives its path.

        Runs `--insecure` unless all three of `ssl_certfile`/`ssl_keyfile`/`ssl_ca_certfile` are
        given. `enable_supernode_auth` defaults to "on exactly when TLS is": with it, only
        SuperNodes registered through `register_supernode` may connect (Task 5). It can't be on
        without TLS - Flower refuses to start ("the flag requires encrypted TLS
        communications", exit code 104, confirmed by actually starting a SuperLink with both)."""
        tls_enabled = bool(ssl_certfile and ssl_keyfile and ssl_ca_certfile)
        if enable_supernode_auth is None:
            enable_supernode_auth = tls_enabled
        if tls_enabled:
            args = ["--ssl-certfile", str(ssl_certfile), "--ssl-keyfile", str(ssl_keyfile),
                    "--ssl-ca-certfile", str(ssl_ca_certfile),
                    "--host", "0.0.0.0", "--port", str(port)]
        else:
            args = ["--insecure", "--host", "0.0.0.0", "--port", str(port)]
        if enable_supernode_auth:
            args.append("--enable-supernode-auth")
        # The app's dependencies are in the image; installing them at run time needs internet.
        args.append("--disable-runtime-dependency-installation")
        model_dir = Path(system_settings.model_dir).resolve()
        model_dir.mkdir(parents=True, exist_ok=True)
        self._saved_model_path = None
        # The ServerApp runs in a process the SuperLink spawns, so it inherits both: MODEL_DIR to
        # save against explicitly, and the working directory for a bare relative file name (which
        # otherwise lands wherever the engine happened to start - Flower_Integration_Plan.md).
        self._supervisor = FlowerProcessSupervisor(
            "flower-superlink", args, cwd=model_dir, extra_env={"MODEL_DIR": str(model_dir)})
        started_at = time.time()
        self._supervisor.start()
        try:
            # `flwr run` right after the start fails with "Connection to the SuperLink is
            # unavailable" - it doesn't wait for the SuperLink itself (seen with real 1.43).
            self._wait_until_listening(port)
            federation = ensure_local_federation(
                port, ca_certfile=ssl_ca_certfile if tls_enabled else None)
            self._supernode_auth = enable_supernode_auth
            self._federation = federation
            console_print(CONSOLE_SOURCE, f"SuperLink listening on port {port} ("
                          + ("TLS, SuperNode authentication on" if tls_enabled else "insecure")
                          + ")")
            if report_running:
                report_running()
            flower_run_id = self.cli.run(self.flower_app.app_dir, federation)
            logging.info("Flower run %s submitted on federation %s", flower_run_id, federation)
            console_print(CONSOLE_SOURCE, f"Flower run {flower_run_id} submitted "
                                          f"({self.flower_app.app_dir})")

            status_dict = self._poll_until_finished(federation, flower_run_id, poll_interval)
            self._print_server_app_log(federation, flower_run_id)
            if not status_is_successful(status_dict.get("status")):
                return False, status_dict.get("status-details") or status_dict.get("status")
            result = self._confirm_model_saved(model_dir, started_at)
            console_print(CONSOLE_SOURCE, f"Model saved: {self._saved_model_path}" if result[0]
                          else f"No model: {result[1]}")
            return result
        except (FlowerProcessError, FlowerCliError) as exc:
            return False, str(exc)
        finally:
            self._federation = None
            self._supervisor.stop()

    def _poll_until_finished(self, federation: str, flower_run_id: str,
                             poll_interval: float) -> dict:
        """Polls `flwr list` until the run is finished and returns its last status. A few failed
        polls in a row are ridden out; the SuperLink process dying ends it at once."""
        last_status = None
        status_errors = 0
        while True:
            self._supervisor.check_alive()
            try:
                status_dict = self.cli.list_run(federation, flower_run_id)
            except FlowerCliError as exc:
                status_errors += 1
                if status_errors >= MAX_CONSECUTIVE_STATUS_ERRORS:
                    raise
                logging.warning("Asking for the status of Flower run %s failed (%d of %d): %s",
                                flower_run_id, status_errors, MAX_CONSECUTIVE_STATUS_ERRORS, exc)
                time.sleep(poll_interval)
                continue
            status_errors = 0
            status = status_dict.get("status")
            if status != last_status:
                console_print(CONSOLE_SOURCE, f"Flower run {flower_run_id}: {status}")
                last_status = status
            if status_is_finished(status):
                return status_dict
            time.sleep(poll_interval)

    def _print_server_app_log(self, federation: str, flower_run_id: str) -> None:
        """Copies the finished run's ServerApp log (strategy, rounds, results) into the console
        log - Flower keeps it per run on the SuperLink, not in the SuperLink's own output."""
        # Only diagnostics: whatever goes wrong here must not change the run's result.
        try:
            for line in self.cli.log(federation, flower_run_id).splitlines():
                shown = console_line(line)
                if shown is None or shown.startswith("Using SuperLink"):
                    continue
                if "Installed: [" in shown:  # the full dependency list of the app's environment
                    shown = shown.split("Installed: [", 1)[0] + "Installed: [...]"
                console_print(SERVER_APP_CONSOLE_SOURCE, shown)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            console_print(SERVER_APP_CONSOLE_SOURCE, f"log not available: {exc}")

    def _wait_until_listening(
            self, port: int, timeout: float = SUPERLINK_STARTUP_TIMEOUT_SECONDS) -> None:
        deadline = time.monotonic() + timeout
        while True:
            self._supervisor.check_alive()
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                    return
            except OSError:
                if time.monotonic() >= deadline:
                    raise FlowerProcessError(
                        f"flower-superlink did not accept connections on port {port} "
                        f"within {timeout:.0f}s")
                time.sleep(0.2)

    def _confirm_model_saved(
            self, model_dir: Path, started_at: float) -> tuple[bool, Optional[str]]:
        model_file = self.flower_app.model_file
        if model_file is None:
            return True, None
        model_path = model_dir / model_file
        if not model_path.is_file():
            return False, (f"The Flower run completed, but its ServerApp saved no model at "
                           f"{model_path} (FlowerApp.model_file)")
        # A file left by an earlier run in the same directory is not this run's model. A small
        # tolerance covers filesystems that store modification times coarser than time.time().
        if os.path.getmtime(model_path) < started_at - 2.0:
            return False, (f"The Flower run completed, but {model_path} was not written during "
                           f"it - it is left over from an earlier run")
        self._saved_model_path = model_path
        return True, None

    def saved_model_path(self) -> Optional[Path]:
        """Aggregator only: the model the last successful run saved, or None if the app declares
        no `model_file` (or the run didn't succeed)."""
        return self._saved_model_path

    def register_supernode(self, public_key: str, *, name: Optional[str] = None) -> None:
        """Aggregator only: allows a clinic's SuperNode (by its OpenSSH EC public key) to connect
        to this run's SuperLink. Safe to call again for the same key - a clinic retries until it
        hears back, so a repeat just succeeds. Raises FlowerCliError while the SuperLink isn't
        up yet (the clinic retries) or when Flower refuses the key."""
        federation = self._federation
        if federation is None:
            raise FlowerCliError("The SuperLink of this run is not running yet")
        if not self._supernode_auth:
            # No allowlist to add to - any SuperNode may connect (insecure local run).
            return
        with self._register_lock:
            if public_key in self._registered_keys:
                return
            with tempfile.NamedTemporaryFile("w", suffix=".pub", delete=False) as key_file:
                key_file.write(public_key)
            key_path = Path(key_file.name)
            try:
                node_id = self.cli.supernode_register(key_path, federation, name=name)
                logging.info("Registered SuperNode %s as node %s", name or "", node_id)
                console_print(CONSOLE_SOURCE, f"Registered SuperNode {name or ''} as node {node_id}")
            except FlowerCliError as exc:
                if not is_already_registered(exc):
                    raise
            finally:
                key_path.unlink(missing_ok=True)
            self._registered_keys.add(public_key)

    def start_as_client(
            self,
            *,
            superlink_address: str,
            root_certificates: Optional[Path] = None,
            auth_private_key: Optional[Path] = None,
            node_config: Optional[dict[str, str]] = None,
    ) -> None:
        """Starts the SuperNode and leaves it running; does not block. `wait_until_client_done()`
        waits for the end of the run, `stop()` ends it early."""
        args = ["--superlink", superlink_address,
                "--max-wait-time", str(SUPERNODE_RECONNECT_TIMEOUT_SECONDS)]
        if root_certificates is not None:
            args += ["--root-certificates", str(root_certificates)]
        else:
            args.append("--insecure")
        if auth_private_key is not None:
            args += ["--auth-supernode-private-key", str(auth_private_key)]
        if node_config:
            pairs = " ".join(f'{key}="{value}"' for key, value in node_config.items())
            args += ["--node-config", pairs]
        self._supervisor = FlowerProcessSupervisor(
            "flower-supernode", args, launcher=SUPERNODE_LAUNCHER,
            watch_for=(SUPERNODE_JOINED_MARKER, *SUPERNODE_ENDED_MARKERS))
        console_print(CONSOLE_SOURCE, f"Starting SuperNode, connecting to {superlink_address} ("
                      + ("TLS" if root_certificates is not None else "insecure")
                      + (", authenticated" if auth_private_key is not None else "") + ")")
        self._supervisor.start()

    def end_client_run(self) -> None:
        """Client only: the platform's aggregator finished the run, so the SuperNode is done."""
        self._run_ended.set()

    def wait_until_client_done(
            self,
            poll_interval: float = SUPERNODE_POLL_INTERVAL_SECONDS,
            exit_grace: float = SUPERNODE_EXIT_GRACE_SECONDS,
            run_ended_grace: float = RUN_ENDED_GRACE_SECONDS,
    ) -> Optional[str]:
        """Blocks until the run is over for this clinic. None once the platform reported the end
        of the run (`end_client_run`), the error otherwise: the SuperNode never got through,
        crashed, or lost the SuperLink and the platform's message didn't follow within
        `run_ended_grace` seconds.

        A SuperNode that is done gets `exit_grace` seconds to exit by itself and is stopped
        after - Flower 1.44's own script would hang on its runtime HTTP API's non-daemon thread,
        which only a signal ends."""
        supervisor = self._supervisor
        if supervisor is None:
            return "flower-supernode was never started"
        ended_at: Optional[float] = None
        while supervisor.is_alive() and not self._run_ended.is_set():
            if ended_at is None and any(supervisor.has_seen(marker)
                                        for marker in SUPERNODE_ENDED_MARKERS):
                ended_at = time.monotonic()
            if ended_at is not None and time.monotonic() - ended_at >= exit_grace:
                logging.info("flower-supernode is done but did not exit; stopping it")
                break
            self._run_ended.wait(poll_interval)
        joined = supervisor.has_seen(SUPERNODE_JOINED_MARKER)
        crashed = supervisor.has_seen(SUPERNODE_CRASHED_MARKER)
        if self._run_ended.is_set() or (
                joined and not crashed and self._run_ended.wait(run_ended_grace)):
            supervisor.stop()
            supervisor.wait()
            console_print(CONSOLE_SOURCE, "Run ended: the platform's aggregator finished it")
            return None
        supervisor.stop()
        exit_code = supervisor.wait()
        if joined and not crashed:
            return ("flower-supernode lost the connection to the platform's SuperLink before "
                    "the run ended")
        output = supervisor.output_tail().strip()
        reason = ("crashed" if crashed
                  else f"exited with code {exit_code} without joining the platform's SuperLink")
        return f"flower-supernode {reason}" + (f": {output}" if output else "")

    @property
    def stopped(self) -> bool:
        """True once `stop()` was called - the SuperNode's exit then is no result of its own."""
        return self._stopped

    def is_alive(self) -> bool:
        return self._supervisor is not None and self._supervisor.is_alive()

    def stop(self) -> None:
        self._stopped = True
        if self._supervisor is not None:
            self._supervisor.stop()
