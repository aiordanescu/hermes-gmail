"""What the tests that need Hermes share."""

import importlib.util
import time

import pytest

HERMES = importlib.util.find_spec("gateway") is not None and importlib.util.find_spec("hermes_cli") is not None
needs_hermes = pytest.mark.skipif(not HERMES, reason="Hermes is not importable; see README, Tests")


def wait_for(check, timeout=30.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")
