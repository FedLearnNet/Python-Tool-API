"""`supernode_entry` wraps Flower's `flower-supernode` entry point; Flower isn't installed in the
test environment, so a fake `flwr` package stands in for it."""
import ssl
import sys
import types

import pytest

from pyfedappwrap.engine.service.flower import supernode_entry


class _Exited(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@pytest.fixture
def fake_flower(monkeypatch):
    """Installs a fake `flwr` whose `flower_supernode` runs `state["run"]`, and records the
    exit-handler phases triggered and the os._exit code."""
    state = {"run": lambda: None, "handlers": []}

    cli = types.ModuleType("flwr.supernode.cli")
    cli.flower_supernode = lambda: state["run"]()
    exit_handler = types.ModuleType("flwr.supercore.exit.exit_handler")
    exit_handler.trigger_exit_handlers = (
        lambda *, run_before_force_exit: state["handlers"].append(run_before_force_exit))
    for name in ("flwr", "flwr.supernode", "flwr.supercore", "flwr.supercore.exit"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "flwr.supernode.cli", cli)
    monkeypatch.setitem(sys.modules, "flwr.supercore.exit.exit_handler", exit_handler)

    def exit_(code):
        raise _Exited(code)
    monkeypatch.setattr(supernode_entry.os, "_exit", exit_)
    return state


def _raise(exc):
    def run():
        raise exc
    return run


def test_losing_the_superlink_on_a_tls_error_is_reported_and_ends_the_process(fake_flower, capsys):
    fake_flower["run"] = _raise(ssl.SSLError("UNEXPECTED_EOF_WHILE_READING"))

    with pytest.raises(_Exited) as exited:
        supernode_entry.main()

    assert exited.value.code == supernode_entry.LOST_SUPERLINK_EXIT_CODE
    assert capsys.readouterr().out.startswith(f"{supernode_entry.LOST_SUPERLINK_MARKER}: SSLError")
    assert fake_flower["handlers"] == [True, False]  # Flower's exit handlers stop its HTTP API


def test_a_refused_connection_counts_as_losing_the_superlink(fake_flower, capsys):
    fake_flower["run"] = _raise(ConnectionRefusedError(111, "Connection refused"))

    with pytest.raises(_Exited) as exited:
        supernode_entry.main()

    assert exited.value.code == supernode_entry.LOST_SUPERLINK_EXIT_CODE
    assert supernode_entry.LOST_SUPERLINK_MARKER in capsys.readouterr().out


def test_any_other_error_is_a_crash(fake_flower, capsys):
    fake_flower["run"] = _raise(ValueError("boom"))

    with pytest.raises(_Exited) as exited:
        supernode_entry.main()

    assert exited.value.code == supernode_entry.CRASHED_EXIT_CODE
    assert capsys.readouterr().out.strip() == f"{supernode_entry.CRASHED_MARKER}: ValueError: boom"
    assert fake_flower["handlers"] == [True, False]


def test_flowers_own_exit_passes_through_untouched(fake_flower, capsys):
    fake_flower["run"] = _raise(SystemExit(305))

    with pytest.raises(SystemExit) as exited:
        supernode_entry.main()

    assert exited.value.code == 305
    assert capsys.readouterr().out == ""
    assert fake_flower["handlers"] == []


def test_a_main_loop_that_returns_lost_the_superlink_and_ends_the_process(fake_flower, capsys):
    """Real Flower 1.44 logs the connection error and returns once it can't reconnect."""
    with pytest.raises(_Exited) as exited:
        supernode_entry.main()

    assert exited.value.code == supernode_entry.LOST_SUPERLINK_EXIT_CODE
    assert capsys.readouterr().out.startswith(supernode_entry.LOST_SUPERLINK_MARKER)
    assert fake_flower["handlers"] == [True, False]


def test_httpx_transport_errors_count_as_losing_the_superlink(monkeypatch):
    httpx = types.ModuleType("httpx")

    class TransportError(Exception):
        pass

    class ConnectError(TransportError):
        pass
    httpx.TransportError = TransportError
    monkeypatch.setitem(sys.modules, "httpx", httpx)

    assert supernode_entry.is_connection_loss(ConnectError("[Errno 111] Connection refused"))
    assert not supernode_entry.is_connection_loss(RuntimeError("boom"))
