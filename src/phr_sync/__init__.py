"""phr-sync: carries YourPHR's records into Health Assistant (see README.md)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("yourphr-sync")
except PackageNotFoundError:  # pragma: no cover - run from a source tree without installing
    __version__ = "0.0.0"
