"""Shipd agent — autonomous review automation for Shipd.ai."""

from importlib.metadata import PackageNotFoundError, version as _version

try:
    __version__ = _version("shipd-agent")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0+unknown"
