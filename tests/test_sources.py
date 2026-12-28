"""What the plugin's own code can't do: start programs or look up something of the host."""

import ast
from pathlib import Path

import pytest

SOURCES = sorted((Path(__file__).resolve().parent.parent / "gmail").rglob("*.py"))
ALLOWED = set("""ast asyncio base64 binascii collections contextlib contextvars dataclasses datetime email errno hashlib hermes_sdk
html importlib ipaddress json logging math mimetypes os pathlib random re ruamel secrets shlex shutil sqlite3 sys threading time
types typing unicodedata urllib.parse weakref""".split())
FORBIDDEN = {"environ", "environb", "getenv", "getenvb", "get_secret", "expanduser", "Path.home", "system", "popen", "spawnv",
             "execv", "__import__"}


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: path.name)
def test_nothing_of_the_host_is_within_reach(path):
    imported, names = set(), set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            imported.add(node.module)
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Attribute):
            owner = node.value.id if isinstance(node.value, ast.Name) else ""
            names |= {node.attr, f"{owner}.{node.attr}"}
        elif isinstance(node, ast.Name):
            names.add(node.id)
    if {name for name in names if name.startswith("socket.")} == {"socket.inet_aton"}:  # reads an address, opens nothing
        imported.discard("socket")
    if path.name == "service_account.py":
        imported -= {"http.client", "jwt", "ssl"}
        assert "HTTPSConnection" in names
    assert not {name for name in imported if not {name, name.split(".")[0]} & ALLOWED}
    assert not names & FORBIDDEN


def test_only_the_two_hosts_of_google_are_named():
    text = "\n".join(path.read_text() for path in SOURCES)
    assert "gmail.googleapis.com" in text and "pubsub.googleapis.com" in text
    for word in ("oauth2.googleapis", "metadata.google", "application_default", "google.auth", "google.cloud", "netrc"):
        assert word not in text
