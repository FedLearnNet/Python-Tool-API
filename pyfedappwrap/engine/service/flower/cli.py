"""Thin wrapper around the `flwr` CLI's `run`/`list`/`log`/`supernode register` subcommands.

Uses Flower's documented `--format json` output wherever the subcommand offers it.
"""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Optional


class FlowerCliError(RuntimeError):
    """A `flwr` CLI invocation failed or returned a response this code can't use."""


class FlowerCli:
    def __init__(self, *, binary: str = "flwr", timeout: float = 60.0):
        self.binary = binary
        self.timeout = timeout

    def run(self, app_dir: Path, federation: str) -> str:
        """Submits a run; returns its run-id as a string (Flower versions send it as a number or
        a string). The answer is `{"success": bool, "run-id": ...}`, or `{"success": false,
        "error-message": "..."}`."""
        response = self._invoke(["run", str(app_dir), federation, "--format", "json"])
        if not response.get("success"):
            raise FlowerCliError(f"flwr run failed: {response.get('error-message', response)}")
        run_id = response.get("run-id")
        if run_id is None:
            raise FlowerCliError(f"flwr run reported success without a run-id: {response}")
        return str(run_id)

    def list_run(self, federation: str, run_id: str) -> dict[str, Any]:
        """Returns the one run's status dict, e.g. {"status": "running" | "finished:completed" |
        "finished:stopped" | ..., "status-details": ...}. Only "status" is always present."""
        response = self._invoke(["list", federation, "--run-id", run_id, "--format", "json"])
        if not response.get("success"):
            raise FlowerCliError(f"flwr list failed: {response.get('error-message', response)}")
        runs = response.get("runs") or []
        matching = [r for r in runs if str(r.get("run-id")) == run_id]
        if not matching:
            raise FlowerCliError(f"flwr list returned no run matching run-id {run_id}: {response}")
        return matching[0]

    def supernode_register(self, public_key_file: Path, federation: str, *,
                           name: Optional[str] = None) -> str:
        """Adds a SuperNode's OpenSSH EC public key to a SuperLink started with
        `--enable-supernode-auth`; returns its node-id. A key that is already registered fails
        (see `is_already_registered`)."""
        args = ["supernode", "register", str(public_key_file), federation, "--format", "json"]
        if name:
            args += ["--name", name]
        response = self._invoke(args)
        if not response.get("success"):
            raise FlowerCliError(f"flwr supernode register failed: {response.get('error-message', response)}")
        node_id = response.get("node-id")
        if node_id is None:
            raise FlowerCliError(f"flwr supernode register reported success without a node-id: {response}")
        return str(node_id)

    def log(self, federation: str, run_id: str) -> str:
        """The run's ServerApp log as plain text (`flwr log` has no JSON format): strategy setup,
        every round, final results."""
        command = [self.binary, "log", run_id, federation, "--show"]
        logging.info("Running: %s", " ".join(command))
        try:
            result = subprocess.run(  # noqa: S603 - args are our own config, not user input
                command, capture_output=True, text=True, timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise FlowerCliError(f"{' '.join(command)} timed out after {self.timeout}s") from exc
        if result.returncode != 0:
            raise FlowerCliError(
                f"{' '.join(command)} failed (exit {result.returncode}): {result.stderr.strip()}")
        return result.stdout

    def _invoke(self, args: list[str]) -> dict[str, Any]:
        command = [self.binary, *args]
        logging.info("Running: %s", " ".join(command))
        try:
            result = subprocess.run(  # noqa: S603 - args are our own config, not user input
                command, capture_output=True, text=True, timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise FlowerCliError(f"{' '.join(command)} timed out after {self.timeout}s") from exc
        output = result.stdout.strip()
        if not output:
            raise FlowerCliError(
                f"{' '.join(command)} produced no output (exit {result.returncode}): {result.stderr.strip()}"
            )
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise FlowerCliError(f"{' '.join(command)} returned non-JSON output: {output}") from exc


def is_already_registered(error: FlowerCliError) -> bool:
    """Flower refuses a public key that is already registered ("Public key already in use"); for a
    retried registration that means the first one went through."""
    return "already in use" in str(error)


def status_is_finished(status: Optional[str]) -> bool:
    return bool(status) and status.startswith("finished:")


def status_is_successful(status: Optional[str]) -> bool:
    return status == "finished:completed"
