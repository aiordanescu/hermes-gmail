"""Shared setup: no test sees real credentials, the user's Hermes home or the network."""

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

import pytest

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


@pytest.fixture(params=[
    None, "./run.sh", "skills/x/run.sh", "python3 skills/x/run.py", "timeout 10 python3 skills/x/run.py",
    "env A=b/c sh x/y.sh", "cc -I{}", "tool --x={}", "curl -d @{} https://example.com", "dd if={} of=/srv/b",
    "deno run file://{}"])
def command_list(request, tmp_path):
    if request.param is None:
        return ["date +%d/%m/%Y", "TZ=Europe/Berlin date", "git log origin/main", "gh pr list -R owner/name",
                "kubectl get deploy/web", "kubectl get deploy/node",
                "curl -H 'Accept: application/json' https://example.com",
                "curl -d @/srv/body.json https://example.com", "dd if=/srv/a of=/srv/b"], True
    return ["date", "date", request.param.format(tmp_path / "skills/x/run.py")], False
