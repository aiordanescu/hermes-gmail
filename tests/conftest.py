"""Shared setup: no test sees real credentials, the user's Hermes home or the network."""

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(Path(__file__).parent)]

for _name in [name for name in os.environ if name.upper().startswith(("GMAIL_", "GOOGLE_", "CLOUDSDK_", "PUBSUB_", "HERMES_"))]:
    del os.environ[_name]
# Anything that is not on this machine goes to a closed port, whichever spelling a library reads.
for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ[_name] = os.environ[_name.lower()] = "http://127.0.0.1:9"
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="hermes-gmail-test-")
atexit.register(shutil.rmtree, os.environ["HERMES_HOME"], ignore_errors=True)

if importlib.util.find_spec("hermes_sdk") is None:
    # Only the adapter and the command line need Hermes, but gmail/__init__.py imports the adapter: go around it.
    sys.modules["gmail"] = types.ModuleType("gmail")
    sys.modules["gmail"].__path__ = [str(ROOT / "gmail")]
