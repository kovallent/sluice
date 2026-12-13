"""Stoplog: a deterministic, fail-closed MCP gateway that puts cost and safety guardrails
between AI agents and data warehouses."""

from importlib.metadata import PackageNotFoundError, version

# The version lives only in pyproject.toml; read it from the installed metadata.
try:
    __version__ = version("stoplog")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0+unknown"
