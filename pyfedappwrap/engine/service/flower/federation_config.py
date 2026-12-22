"""Ensures a `[superlink.<name>]` entry exists in Flower's configuration file
(`$FLWR_HOME/config.toml`, default `~/.flwr/config.toml`) so `flwr run`/`flwr list` have a named
SuperLink connection to target: the aggregator's own SuperLink at `127.0.0.1:<port>`. Other
sections of the file are left alone.

The SuperLink serves all its APIs on one port with one TLS configuration, so even over loopback
`flwr` needs the CA certificate once the SuperLink runs with TLS.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

FEDERATION_NAME = "flnet-local"

_SECTION_RE = re.compile(
    r"\n?\[superlink\." + re.escape(FEDERATION_NAME) + r"\]\n(?:[^\[].*\n?)*"
)


def flwr_home() -> Path:
    """$FLWR_HOME, else ~/.flwr: where `flwr` looks for its configuration (the tool images don't
    set XDG_DATA_HOME, which Flower would use before ~)."""
    if os.environ.get("FLWR_HOME"):
        return Path(os.environ["FLWR_HOME"])
    return Path.home() / ".flwr"


def config_toml_path() -> Path:
    return flwr_home() / "config.toml"


def ensure_local_federation(port: int, *, name: str = FEDERATION_NAME,
                             ca_certfile: Optional[Path] = None) -> str:
    """Idempotently points `[superlink.<name>]` at 127.0.0.1:<port>. Returns `name`. Pass
    `ca_certfile` when the SuperLink at that port runs with TLS."""
    path = config_toml_path()
    if ca_certfile is not None:
        connection = f"root-certificates = \"{ca_certfile}\""
    else:
        connection = "insecure = true"
    section = f"[superlink.{name}]\naddress = \"127.0.0.1:{port}\"\n{connection}\n"

    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    without_section = _SECTION_RE.sub("", existing).rstrip("\n")

    if "[superlink]" in without_section:
        new_content = without_section + "\n\n" + section
    else:
        new_content = f"[superlink]\ndefault = \"{name}\"\n\n" + without_section.lstrip("\n")
        new_content = new_content.rstrip("\n") + "\n\n" + section

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_content, encoding="utf-8")
    return name
