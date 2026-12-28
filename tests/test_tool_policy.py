import pytest

from gmail import tool_policy
from gmail.config import READING_TOOLS, ScriptRule, ToolRules

REQUEST = tool_policy.request_id("18c1f00d")


@pytest.fixture
def home(tmp_path):
    (tmp_path / "scripts").mkdir()
    for name in ("deals.py", "search.py", "other.py"):
        (tmp_path / "scripts" / name).touch()
    return tmp_path


def refusal(tool, args, home, *, allow=("terminal", "browser_exec", "web_search"), writes_memory=False,
            local_files=()):
    scripts = (ScriptRule(str(home / "scripts/deals.py"), ""), ScriptRule("$HERMES_HOME/scripts/search.py", "--request-id"))
    rules = ToolRules(frozenset(allow), scripts, ("date", "date -u"), frozenset({"shop.example.net", "example.org"}),
                      frozenset(local_files))
    return tool_policy.refusal(tool, args, rules, REQUEST, home, writes_memory, lambda path: path == home / "own.png")


def test_request_id():
    assert REQUEST == tool_policy.request_id("18c1f00d") != tool_policy.request_id("18c1f00e")
    assert REQUEST.isalnum() and len(REQUEST) == 16 and "18c1f00d" not in REQUEST


def test_only_listed_tools(home):
    assert refusal("web_search", {"query": "x"}, home) is None
    for tool in ("write_file", "execute_code", "Terminal", "web_search ", "", "mcp_mail_send"):
        assert "not available" in refusal(tool, {}, home)


def test_without_rules_there_are_only_reading_tools(home):
    for tool in ("terminal", "browser_exec", "execute_code", "write_file", "patch", "read_file", "cronjob_manage",
                 "delegate_task", "process_manage", "session_search"):
        assert refusal(tool, {"command": "date"}, home, allow=READING_TOOLS)
    assert refusal("web_extract", {"urls": []}, home, allow=READING_TOOLS) is None


def test_memory_and_skill_edits(home):
    for allow in ((), ("memory",), ("skill_manage",), ("memory", "skill_manage")):
        named = "skill_manage" in allow
        for writes in (False, True):
            assert (refusal("memory", {}, home, allow=allow, writes_memory=writes) is None) == writes
            assert (refusal("skill_manage", {}, home, allow=allow, writes_memory=writes) is None) == (named and writes)
    assert refusal("write_file", {}, home, writes_memory=True)


# -- vision_analyze -----------------------------------------------------------


@pytest.mark.parametrize("tool, name", [("vision_analyze", "image_url"), ("video_analyze", "video_url")])
def test_local_files(home, tool, name):
    (home / "link.png").symlink_to("/etc/hosts")
    home = home.resolve()
    own = str(home / "own.png")

    def opens(source, **options):
        return refusal(tool, {name: source, "question": "?"}, home, allow=(tool,), **options) is None

    for source in (own, f"file://{own}", f" FILE://{own} ", f"{home}/scripts/../own.png", "https://example.com/a.png",
                   "http://example.com/a.png", "data:image/png;base64,AAAA"):
        assert opens(source), source
    for source in ("/etc/hosts", "file:///etc/hosts", f"{home}/other.png", f"{home}/link.png", "own.png", "~/own.png", "", None, 5,
                   f"{own}/../other.png", "Data:image/x.png", "HTTPS:/x/../etc/hosts", "\0", f"{home}"):
        assert not opens(source), source
        assert opens(source, local_files=(tool,))


@pytest.mark.parametrize("result, name", [
    ('{"screenshot_path": "/tmp/a.png"}', "a.png"), ({"_multimodal": True, "meta": {"screenshot_path": "/tmp/b.png"}}, "b.png"),
    ('{"output": "/tmp/a.png"}', ""), ("", ""), ("[1]", ""), ('{"screenshot_path": 5}', ""), (None, "")])
def test_the_screenshot_of_a_call(result, name):
    found = tool_policy.screenshot(result)
    assert (found.name if found else "") == name


# -- terminal -----------------------------------------------------------------


def terminal(command, home, **options):
    return refusal("terminal", {"command": command, **options}, home)


def test_allowed_commands(home):
    for command in (
            "date", " date -u ", f"python3 {home}/scripts/deals.py", f"python3 '{home}/scripts/deals.py' --max 5",
            "python3 $HERMES_HOME/scripts/deals.py", "python3 ${HERMES_HOME}/scripts/deals.py a",
            'python3 "$HERMES_HOME/scripts/deals.py" a', f"python3 {home}/scripts/../scripts/deals.py",
            f"python3 {home}/scripts/deals.py 'cats & dogs; $5 (new) > old | `x` *' \"what's up?\"",
            f"python3 {home}/scripts/deals.py c\u0103\u0219ti",
            f"python3 {home}/scripts/search.py --request-id {REQUEST} --query tv",
            f"python3 {home}/scripts/search.py tv --request-id={REQUEST}"):
        assert terminal(command, home) is None, command
    assert terminal("date", home, timeout=60, background=False, pty=False, workdir="", heartbeat=0) is None


def test_other_commands(home):
    script = f"python3 {home}/scripts/deals.py"
    for command in (
            "", "ls", "date -R", "Date", "/bin/date", "date date", "python3", "python3 -c 'print(1)'", "python3 -m http.server",
            f"python3 -i {home}/scripts/deals.py", f"python {home}/scripts/deals.py", f"/usr/bin/python3 {home}/scripts/deals.py",
            f"{home}/scripts/deals.py", f"python3 {home}/scripts/other.py", f"python3 {home}/scripts/deals.pyc",
            f"python3 {home}/scripts/deals.py/../other.py", "python3 scripts/deals.py", "python3 ./deals.py", "python3 -",
            f"env {script}", f"PYTHONPATH=/tmp {script}", f"sudo {script}", "bash -c date", "'date -u' x",
            "python3 /HERMES_HOMEX/scripts/deals.py"):
        assert terminal(command, home), command


@pytest.mark.parametrize("tail", [
    "; ls", " && ls", " & ls", " &", " | sh", " || ls", " > /tmp/x", " >> x", " < /etc/passwd", " <(ls)", " $(ls)", " `ls`",
    " $HOME", " ${HOME}", " $HERMES_HOME/x", " \"$HOME\"", " \"$(ls)\"", " \"`ls`\"", "\nls", "\rls", " 'a\nb'", " \\; ls",
    " \"a\\\"; ls\"", " 'a'\\''; ls'", " 'open", " \"open", " *", " ?", " [a]", " {a,b}", " ~/x", " !!", " # x", " $'\\x41'",
    "\x00", " (ls)"])
def test_shell_syntax_is_refused(home, tail):
    assert "one simple command" in terminal(f"python3 {home}/scripts/deals.py{tail}", home)
    assert terminal(f"date{tail}", home)


@pytest.mark.parametrize("options", [
    {"background": True}, {"pty": True}, {"workdir": "/tmp"}, {"notify": True}, {"heartbeat": 60}, {"code": "x"},
    {"background": "true"}, {"env": {"PYTHONPATH": "/tmp"}}])
def test_terminal_options(home, options):
    assert next(iter(options)) in terminal("date", home, **options)


def test_a_command_must_be_text(home):
    for command in (None, 5, ["date"], {"a": 1}):
        assert terminal(command, home)
    assert refusal("terminal", {}, home)


def test_a_link_counts_as_what_it_points_to(home):
    (home / "alias.py").symlink_to(home / "scripts/deals.py")
    (home / "trap.py").symlink_to(home / "scripts/other.py")
    assert terminal(f"python3 {home}/alias.py", home) is None
    assert terminal(f"python3 {home}/trap.py", home)


@pytest.mark.parametrize("kind", ["scripts", "commands"])
@pytest.mark.parametrize("location", ["parent", "grandparent", "link in", "link out", "chain", "profile", "alias", "case"])
def test_terminal_checks_skill_folders_at_each_call(home, kind, location):
    folder = home / ("skills" if location == "profile" else "external")
    folder.mkdir()
    script = folder / "scripts" / "run.py"
    script.parent.mkdir()
    script.touch()
    path = script
    if location == "alias":
        (home / "skills").symlink_to(folder)
    if location == "case":
        folder.rename(home / "skills")
        path = home / "SKILLS/scripts/run.py"
        if not path.exists():  # case-sensitive filesystem
            path = home / "skills/scripts/run.py"
    if location in ("link out", "chain"):
        script.unlink()
        script.symlink_to(home / "scripts/deals.py")
    if location in ("link in", "chain"):
        path = home / "link.py"
        path.symlink_to(script)
    command = f'python3 "{path}"'
    scripts = (ScriptRule(str(path), ""),) if kind == "scripts" else ()
    commands = (command,) if kind == "commands" else ()
    rules = ToolRules(frozenset({"terminal"}), scripts, commands, frozenset())

    def run():
        return tool_policy.refusal("terminal", {"command": command}, rules, REQUEST, home, True, lambda path: False)

    if location not in ("profile", "alias", "case"):
        assert run() is None
        ((script.parent if location == "parent" else folder) / "SKILL.md").touch()
    assert "skill folder" in (run() or "")


def test_the_script_path_in_the_call_and_the_rule_both_count(home):
    (home / "skills").mkdir()
    alias = home / "skills/alias.py"
    alias.symlink_to(home / "scripts/deals.py")
    assert "skill folder" in (terminal("python3 $HERMES_HOME/skills/alias.py", home) or "")
    rules = ToolRules(frozenset({"terminal"}), (ScriptRule(str(alias), ""),), (), frozenset())
    assert tool_policy.refusal("terminal", {"command": f"python3 {home}/scripts/deals.py"},
                               rules, REQUEST, home, True, lambda path: False)


def test_slashes_in_commands(home, command_list):
    commands, allowed = command_list
    rules = ToolRules(frozenset({"terminal"}), (), tuple(commands), frozenset())
    for command in commands:
        result = tool_policy.refusal("terminal", {"command": command}, rules, REQUEST, home, False, lambda path: False)
        if allowed or command == "date":
            assert result is None, command
        else:
            assert "commands entry 3" in (result or "") and "skill folder" in result and command not in result


def test_relative_command_paths_are_checked_again_at_each_call(home, monkeypatch):
    monkeypatch.chdir(home)
    work = home / "work folder"
    work.mkdir()
    (home / "alias").symlink_to(work)
    commands = ("run.py", "./run.sh", "python3 alias/run.py", "cat 'work folder/run.py'", f"tool --x='{work}/run.py'")
    rules = ToolRules(frozenset({"terminal"}), (), commands, frozenset())

    def check(command):
        return tool_policy.refusal("terminal", {"command": command}, rules, REQUEST, home, False, lambda path: False)

    assert not any(map(check, commands))
    (work / "SKILL.md").touch()
    assert all(map(check, commands[2:]))
    monkeypatch.chdir(work)
    assert all(map(check, commands))


def test_only_unknown_prefixes_get_a_relative_lookup(home, monkeypatch):
    monkeypatch.setenv("HOME", str(home / "user"))
    work = home / "gateway/work"
    work.mkdir(parents=True)
    (work / "SKILL.md").touch()
    monkeypatch.chdir(work.parent)

    def check(root):
        command = f"bash -c 'ls {root}/work/skills/'"
        tool_policy.check_terminal(ToolRules(frozenset({"terminal"}), (), (command,), frozenset()), home)

    for root in ("~", "$HOME", "${HOME}", "$HERMES_HOME", "${HERMES_HOME}"):
        check(root)
    with pytest.raises(tool_policy.ConfigError, match="skill folder"):
        check("$H")


def test_deleted_gateway_folder(home, monkeypatch):
    gone = home / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert terminal("date", home) is None
    rules = ToolRules(frozenset({"terminal"}), (), ("skills/x/run.sh",), frozenset())
    with pytest.raises(tool_policy.ConfigError, match="skill folder"):
        tool_policy.check_terminal(rules, home)


@pytest.mark.parametrize("bad", ["\0", "\ud800", "\udcff"])
def test_invalid_terminal_folder_is_ignored(home, bad):
    rules = ToolRules(frozenset({"terminal"}), (), ("date",), frozenset())
    for cwd in (bad, f"{home}/skills/{bad}"):
        tool_policy.check_terminal(rules, home, cwd=cwd)
        assert tool_policy.refusal("terminal", {"command": "date"}, rules, REQUEST, home, False, lambda path: False, cwd) is None


def test_non_paths_and_unreadable_relative_arguments(home):
    (home / "locked").mkdir(mode=0)
    try:
        for word in ("locked/arg", "/a" + "b" * 4096 + "/arg", "/one\0two/arg"):
            command = f"python3 /srv/report.py '{word}'"
            rules = ToolRules(frozenset({"terminal"}), (), (command,), frozenset())
            assert tool_policy.refusal("terminal", {"command": command}, rules, REQUEST, home, False, lambda path: False) is None
    finally:
        (home / "locked").chmod(0o700)


def test_a_home_that_the_shell_would_split(home):
    home = home / "two words"
    assert terminal("python3 $HERMES_HOME/scripts/deals.py", home)
    assert terminal('python3 "$HERMES_HOME/scripts/deals.py"', home) is None


def test_a_folder_that_is_called_like_the_placeholder(home):
    for path in ("/HERMES_HOME/scripts/deals.py", "'/HERMES_HOME'/scripts/deals.py", '/"HERMES"_HOME/scripts/deals.py'):
        assert refusal("terminal", {"command": f"python3 {path} x"}, home)
    assert refusal("terminal", {"command": 'python3 "$HERMES_HOME/scripts/deals.py" x'}, home) is None


@pytest.mark.parametrize("arguments", [
    "", "--request-id", "--request-id wrong", "--request-id=wrong", "--request-id=", f"--request_id {REQUEST}",
    f"--request-id {REQUEST} --request-id wrong", f"--request-id wrong --request-id {REQUEST}",
    f"--request-id {REQUEST} --request-i wrong", f"--request-id {REQUEST} --req=wrong", f"--request-i {REQUEST}",
    f"-- --request-id {REQUEST}", f"--request-id {REQUEST.upper()}x", f"--request-id '{REQUEST} '", f"'--request-id {REQUEST}'"])
def test_the_request_id_is_needed_and_repeated(home, arguments):
    assert f"--request-id {REQUEST}" in terminal(f"python3 {home}/scripts/search.py {arguments}", home)


# -- browser_exec -------------------------------------------------------------


def browser(code, home, **options):
    return refusal("browser_exec", {"code": code, **options}, home)


SHOPPING = '''
# Comparing two shops
import json, re
import urllib.parse
from datetime import datetime
from html import unescape
query = urllib.parse.quote_plus("noise cancelling (headphones) & more")
new_tab(f"https://www.example.com/search?q={query}&sort=price")
wait_for_load()
js("document.querySelector('#accept-cookies, .cookie-banner button')?.click()")
html = js("document.documentElement.outerHTML")
time = re.search(r"\\d+:\\d+", html)
rows = js("""(() => [...document.querySelectorAll('a.product')].map(a => ({name: a.innerText, url: a.href,
    price: a.closest('div').querySelector("[data-price]").textContent + ' lei'})))()""")
items = [r for r in rows if r["url"].startswith("https://")]
nodes = cdp("Accessibility.getFullAXTree")["nodes"]
cdp("Page.navigate", url="https://example.com/a")
print(json.dumps(items[:5]), html.count("x"), datetime.now(), unescape("&amp;"), page_info()["url"])
'''


def test_ordinary_browsing(home):
    assert browser(SHOPPING, home, session="shop", timeout_s=120, local=False) is None
    for code in ("new_tab()", "goto_url('about:blank')", "goto_url(url)", "goto_url(items[0]['url'])",
                 "import json as j\nprint(j.dumps(1))", "import urllib.parse as p\nprint(p.quote('x'))",
                 "from urllib import parse\nprint(parse.quote('x'))", "print('Cookie policy: see https://example.com/')",
                 "print('Storage: 128 GB', 'Download speed: 5', 'version 1.2.3')", "js('// note\\n1')",
                 "print(json.dumps({}))", "url = 'https://example.com:8443/x'", "x = 'https://8.8.8.8/'",
                 r"import re; re.findall(r'https?://[^\s]+', js('document.body.innerText'))"):
        assert browser(code, home) is None, code


def test_browser_options(home):
    assert "local" in browser("page_info()", home, local=True)
    assert browser("page_info()", home, profile="me")


@pytest.mark.parametrize("code", ["x = (", "\x00", "(" * 5000, "x = " + "-" * 200_000 + "1", None, 5])
def test_what_python_cannot_read_is_refused(home, code):
    problem = browser(code, home)
    assert problem == "This is not valid Python." or code in (None, 5)


@pytest.mark.parametrize("code", [
    "import os", "import os.path", "import json, os", "import urllib", "import urllib.request", "import requests as json",
    "from os import environ", "from urllib import request", "from urllib.request import urlopen", "from . import x",
    "from json import *", "from json import codecs", "from json.decoder import scanner", "from re import _compiler",
    "def f():\n  import subprocess", "import html.parser", "import builtins"])
def test_other_imports(home, code):
    assert "import of" in browser(code, home)


@pytest.mark.parametrize("code", [
    "open('/etc/passwd')", "exec('x')", "eval('x')", "compile('x', 'x', 'exec')", "__import__('os')", "input()", "globals()",
    "locals()", "vars()", "breakpoint()", "getattr(js, 'x')", "setattr(a, 'b', 1)", "delattr(a, 'b')", "f = open",
    "print(*map(eval, ['1']))", "__builtins__['open']", "js.__globals__", "().__class__.__bases__[0].__subclasses__()",
    "x.__dict__", "os.system('ls')", "sys.modules", "subprocess.run(['ls'])", "Path('/x').read_text()", "socket.socket()",
    "urllib.request.urlopen('https://example.com')", "import urllib.parse\nurllib.request", "json.codecs.open('x')",
    "import re\nre.enum.sys", "import json\nm = json\nm.codecs", "import json\nprint([json][0].codecs)",
    "import urllib.parse\np = urllib.parse", "import time as t\nx = t", "upload_file('input', '/etc/passwd')",
    "builtins.open('x')", "importlib.import_module('os')", "import datetime\ndatetime.sys"])
def test_ways_out_of_the_browser(home, code):
    assert browser(code, home), code


@pytest.mark.parametrize("code", [
    "js('document.cookie')", "js('const d = document; d.cookie')", "js('document[\"cookie\"]')", "js('document[\"coo\" + \"kie\"]')",
    "js('document.coo' + 'kie')", "js('document?.cookie')", "js(r'document[\"\\x63ookie\"]')", "js('({cookie} = document)')",
    "x = 'cook'; js(f'document.cookie{x}')", "js('localStorage.token')", "js('window[\"localStorage\"]')",
    "js('sessionStorage.length')", "js('indexedDB.databases()')", "js('cookieStore.getAll()')", "js('caches.keys()')",
    "js('eval(atob(\"eA==\"))')", "js('new Function(\"x\")()')", "js('a.download = \"x\"')",
    "cdp('Network.getCookies')", "cdp('Network.getAllCookies')", "cdp('Storage.getCookies')", "cdp('Network.' + 'getCookies')",
    "cdp('Page.getCookies')", "cdp('DOMStorage.getDOMStorageItems')", "cdp('IndexedDB.requestDatabaseNames')",
    "cdp('Browser.setDownloadBehavior')", "cdp('Page.setDownloadBehavior')", "cdp('IO.read')", "f = cdp; f('Network.setCookie')",
    "cdp('DOM.setFileInputFiles', files=['/etc/passwd'])", "cdp(method)", "cdp(f'Network.{x}')", "cdp('Network.get' + name)",
    "cdp(method='Network.getCookies')", "cdp(method=m)", "x = b'Network.getCookies'"])
def test_cookies_storage_and_downloads(home, code):
    assert browser(code, home), code


@pytest.mark.parametrize("code", [
    "goto_url('file:///etc/passwd')", "goto_url('FILE:/etc/passwd')", "new_tab('chrome://settings')", "goto_url('javascript:x')",
    "goto_url('view-source:https://example.com')", "goto_url('data:text/html,x')", "goto_url('localhost:9222')",
    "goto_url('example.com')", "goto_url(url='file:///x')", "js('fetch(\"ws://example.com\")')", "goto_url('ftp://example.com')",
    "goto_url('http://localhost:8123')", "goto_url('http://LOCALHOST')", "goto_url('http://127.0.0.1')", "goto_url('http://127.1/')",
    "goto_url('http://2130706433/')", "goto_url('http://0x7f000001/')", "goto_url('http://0177.0.0.1/')",
    "goto_url('http://[::1]/')", "goto_url('http://[::ffff:10.0.0.1]/')", "goto_url('http://[fe80::1]:80/')",
    "goto_url('http://10.1.2.3/')", "goto_url('http://172.16.0.1/')", "goto_url('https://192.168.0.1:9443/api')",
    "goto_url('http://169.254.169.254/latest/meta-data')", "goto_url('http://100.64.0.1/')", "goto_url('http://0.0.0.0/')",
    "goto_url('http://nas/')", "goto_url('http://nas.local/')", "goto_url('http://nas.local.:80/')", "goto_url('http://nas.lan')",
    "goto_url('http://db.internal/')", "goto_url('http://127.0.0.1.nip.io/')", "goto_url('http:/127.0.0.1/')",
    "goto_url('http:\\\\\\\\nas\\\\x')", "goto_url('https://example.com@nas/')", "goto_url('https://example.com:x@example.com/')",
    "goto_url('http://' + '192.168.0.1')", "goto_url(f'http://{host}/')", "goto_url('https://example.com' + rest)",
    "goto_url('http://\uff11\uff12\uff17.0.0.1/')", "goto_url('http://127\u30020\u30020\u30021/')", "goto_url('http://%6c%6f/')",
    "js('fetch(\"//192.168.0.1/\")')", "js('location=\"http://nas/\"')", "hosts = ['192.168.0.1']", "http_get('http://nas/')"])
def test_addresses(home, code):
    assert browser(code, home), code


@pytest.mark.parametrize("code", [
    "goto_url('https://shop.example.net/x')", "goto_url('https://SHOP.example.net')", "goto_url('https://example.org')",
    "goto_url('https://mail.example.org:443/')", "js('location = \"//example.org\"')", "host = 'example.org'",
    "goto_url('https://example' + '.org/')", "goto_url('https://example.org./')", "goto_url('https://e\\u0078ample.org')"])
def test_blocked_hosts(home, code):
    assert "the site" in browser(code, home)


def test_neighbours_of_blocked_hosts(home):
    for host in ("example.net", "other.example.net", "notexample.org", "my-example.org"):
        assert browser(f"goto_url('https://{host}/')", home) is None, host


def test_the_script_in_a_refusal_works_in_the_turns_profile(home):
    from gmail.config import load
    rules = load({"address": "agent@example.com", "allow_from": ["alice@example.com"],
                  "tools": {"allow": ["terminal"], "scripts": [{"path": "${HERMES_HOME}/scripts/a file.py"}]}},
                 home / "profiles/mail").tools

    def run(command):
        return tool_policy.refusal("terminal", {"command": command}, rules, REQUEST, home, False, lambda path: False)

    hint = run("pwd").partition("runs only: ")[2].partition(" ...")[0]
    assert "profiles/mail" not in hint and run(hint) is None
