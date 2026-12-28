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
    None, "skills/x/run.sh", "python3 skills/x/run.py", "timeout 10 python3 skills/x/run.py",
    "env A=b/c sh x/y.sh", "cc -I{}/run.py", "tool --x={}/run.py", "curl -d @{}/run.py https://example.com",
    "dd if={}/run.py of=/srv/b", "deno run file://{}/run.py", "eval 'python3 {}/run.py'",
    "su shop -c 'python3 {}/run.py'", "watch 'python3 {}/run.py'", "java -cp /srv/lib:{}/run.py Main",
    "tool 'input=one,{}/run.py;two'", "tool 'read(\"{}/run.py\")'", ".hermes/skills/x/run.py",
    "eval 'python3 $HERMES_HOME/skills/x/run.py'", "bash -c 'python3 $HERMES_HOME/skills/x/run.py'",
    "bash -c 'true;${HERMES_HOME}/skills/x/run.sh'",
    "flock /srv/lock -c 'python3 $HERMES_HOME/skills/x/run.py'", "bash -c 'python3 ~/skills/x/run.py'",
    "eval 'python3 $HOME/skills/x/run.py'", "bash -c 'python3 ${HOME}/skills/x/run.py'",
    "bash -c 'true&&{}/run.sh'", "bash -c 'true|{}/run.sh'", "bash -c 'cat<{}/run.sh'", "bash -c 'true;{}/run.sh'",
    "bash -c 'python3 ${HERMES_HOME:-$HOME/.hermes}/skills/x/run.py'", "eval 'python3 ${HERMES_HOME%/}/skills/x/run.py'",
    "bash -c 'python3 \"$H\"/skills/x/run.py'", "bash -c 'python3 \"${HERMES_HOME:-$HOME/.hermes}\"/skills/x/run.py'",
    "sh -c '$(hermes_home)/skills/x/run.sh'", "sh -c '`hermes_home`/skills/x/run.sh'", "sh -c '$H/skills/x/run.sh'"])
def command_list(request, tmp_path, monkeypatch):
    if request.param == "env A=b/c sh x/y.sh":
        (tmp_path / "x").mkdir()
        (tmp_path / "x/SKILL.md").touch()
    if request.param and any(prefix in request.param for prefix in ("~/", "$HOME/", "${HOME}/")):
        monkeypatch.setenv("HOME", str(tmp_path))
    if request.param == ".hermes/skills/x/run.py":
        user = tmp_path / "user"
        user.mkdir()
        (user / ".hermes").symlink_to(tmp_path)
        monkeypatch.setenv("HOME", str(user))
    if request.param is None:
        return ["date +%d/%m/%Y", "TZ=Europe/Berlin date", "git log origin/main", "gh pr list -R owner/name",
                "kubectl get deploy/web", "kubectl get deploy/node",
                "curl -H 'Accept: application/json' https://example.com",
                "curl -d @/srv/body.json https://example.com", "dd if=/srv/a of=/srv/b",
                "kubectl exec deploy/web -- date", "gh issue list -R owner/name --label python",
                "git log origin/main -- node", "docker run --rm ghcr.io/owner/image python -V",
                "python3 /srv/report.py --repo owner/name", "env TZ=Europe/Berlin date", "timeout 10 git log origin/main",
                "./run.sh", "python3 ./run.py", "python3 run.py", "env A=b/c sh x/y.sh",
                "awk '{print $1}' /srv/a.txt", "bash -c 'echo $HOME'", "sh -c 'date && ls ~/work'",
                "bash -c 'cd $HOME/work && ls docs'", "sh -c 'echo ${USER:-nobody}/x'",
                "bash -c 'tar czf /srv/b-$(date +%F).tgz /srv/data'", "bash -c 'ls $HOME/work/skills/'",
                "bash -c 'python3 ${HERMES_HOME:-$HOME/.hermes}/scripts/ok.py'"], True
    return ["date", "date", request.param.replace("{}", str(tmp_path / "skills/x"))], False
