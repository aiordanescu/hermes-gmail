"""Which tool calls a mail may cause.

A safety net against careless instructions and against ones that came in with a forwarded mail or a web page. It is not
a sandbox: whoever can make the model write code can hide what the code does. What a mail must never reach has to be
out of reach of the whole Hermes process.
"""

import ast
import errno
import hashlib
import ipaddress
import json
import os
import re
import shlex
import socket
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from importlib import import_module
from pathlib import Path

from .config import FILE_TOOLS, SIMPLE_COMMAND_RE, ConfigError, ScriptRule, ToolRules, expand_path


MEMORY_TOOLS = frozenset({"memory", "skill_manage"})
MEMORY_CLOSED = "Memory writes and skill edits are not allowed for this email conversation."


def request_id(gmail_id: str) -> str:
    return hashlib.sha256(f"hermes-gmail-request:{gmail_id}".encode()).hexdigest()[:16]


def refusal(tool_name: str, args: Mapping[str, object], rules: ToolRules, request_id: str, hermes_home: Path,
            writes_memory: bool, own_file: Callable[[Path], bool], cwd: object = None) -> str | None:
    """Why the call is refused, in words the model can act on. None: it may run. ``own_file`` says whether a file
    came with the mail or was made for it."""
    if tool_name in MEMORY_TOOLS:
        if not writes_memory:
            return MEMORY_CLOSED
        if tool_name == "memory":
            return None
    if tool_name not in rules.allow:
        return f"The tool {tool_name} is not available for email."
    if tool_name == "terminal":
        try:
            return _terminal(args, rules, request_id, hermes_home, cwd)
        except _InSkillFolder as exc:
            return exc.refusal
        except ConfigError as exc:
            return str(exc)
    if tool_name == "browser_exec":
        return _browser(args, rules)
    if tool_name in FILE_TOOLS and tool_name not in rules.local_files:
        return _file(tool_name, args.get(FILE_TOOLS[tool_name]), own_file)
    return None


# -- vision_analyze and video_analyze -----------------------------------------


def _file(tool_name: str, source: object, own_file: Callable[[Path], bool]) -> str | None:
    """They take a web address, a data: address or a path, and read any path that Hermes itself can read. What is a path
    goes as in Hermes (tools/image_source.py): everything that does not begin like an address, in small letters."""
    text = source.strip() if isinstance(source, str) else ""
    if text.startswith(("http://", "https://", "data:")):
        return None
    path = Path(re.sub("^file://", "", text, flags=re.IGNORECASE))
    try:
        # A relative path, or one with a ~, is never one that we named.
        if path.is_absolute() and own_file(path.resolve()):
            return None
    except (OSError, ValueError, RuntimeError):
        pass
    return f"For email {tool_name} opens only the pictures of this mail, web addresses and new screenshots of the browser."


def screenshot(result: object) -> Path | None:
    """The file that a call of browser_exec has just made. Hermes names it only when it is newer than the call."""
    try:
        found = result if isinstance(result, Mapping) else json.loads(str(result))
        path = (found.get("meta") or found).get("screenshot_path")
        return Path(path).resolve() if path else None
    except (ValueError, TypeError, AttributeError, OSError):
        return None


def _surplus(args: Mapping[str, object], known: set[str]) -> str:
    """The first option that is switched on and not known to be harmless."""
    return next((name for name, value in args.items() if name not in known and value), "")


# -- terminal -----------------------------------------------------------------


class _InSkillFolder(ConfigError):
    """Only the settings error names the local folder. The tool reply goes to the model."""

    def __init__(self, setting: str, folder: Path):
        self.refusal = f"tools.{setting}: move the script and any links to it out of the skill folder"
        super().__init__(f"{self.refusal} {folder}")


def _exists(path: Path) -> bool:
    """Unlike Path.exists(), propagate errors such as a parent we cannot search."""
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _folders(path: Path, checked: set[Path]) -> Iterable[Path]:
    """Walk each link as well as its target. A link in a skill can itself be replaced, even halfway down a chain."""
    folder = Path(path.anchor)
    remaining = list(reversed(path.parts[1:]))
    links = 0
    while remaining:
        if folder not in checked:
            yield folder
            checked.add(folder)
        part = remaining.pop()
        child = folder / part
        if child not in checked and child.is_symlink():
            links += 1
            if links > 40:
                raise OSError
            target = child.readlink()
            if target.is_absolute():
                folder = Path(target.anchor)
                target = target.relative_to(target.anchor)
            remaining.extend(reversed(target.parts))
        else:
            folder = folder.parent if part == ".." else child


def _check_paths(paths: Iterable[Path], home: Path, setting: str, extra: tuple[Path, ...] = (),
                 bases: Iterable[Path] = ()) -> None:
    checked = set()
    try:
        roots = (home.resolve() / "skills", *extra)
        existing = [root for root in roots if _exists(root)]
        # For a future folder there is no inode yet to compare on a case-insensitive volume.
        missing = {str(root).casefold() for root in roots if root not in existing}
        for path in paths:
            candidates = (path,) if path.is_absolute() else (base / path for base in bases)
            for candidate in candidates:
                try:
                    for folder in _folders(candidate, checked):
                        if (str(folder).casefold() in missing or _exists(folder / "SKILL.md")
                                or (existing and _exists(folder) and any(folder.samefile(root) for root in existing))):
                            raise _InSkillFolder(setting, folder)
                except OSError as exc:
                    # Relative arguments need not be files at all. An absolute path must be checkable.
                    if path.is_absolute() and not (bases and exc.errno == errno.ENAMETOOLONG):
                        raise
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"tools.{setting}: use a path the gateway can check for skill folders") from exc


def _inner_words(word: str) -> list[str]:
    """The words of a command in quotes, as the shell that gets it would see them."""
    lexer = shlex.shlex(word, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        return list(lexer)
    except ValueError:
        return []


def _check_command(command: str, home: Path, position: int, extra: tuple[Path, ...] = (), cwd: object = None) -> None:
    user = Path(os.path.expandvars("${HOME}"))
    try:
        here = Path.cwd()
    except OSError:  # deleted since the start
        here = home
    bases = {here, user, home}
    if isinstance(cwd, str) and (cwd := cwd.strip()) not in ("", ".", "auto", "cwd"):
        folder = user / cwd[2:] if cwd.startswith("~/") else expand_path(cwd, home)
        path = os.path.expandvars(str(folder))
        if not re.search(r"[\0\ud800-\udfff]", path):
            bases.add(here / path)

    # For a prefix only a second shell can fill in, also check the rest as a relative path.
    words = set(shlex.split(command))
    known = {"$HOME", "${HOME}", "$HERMES_HOME", "${HERMES_HOME}"}
    prefix = re.compile(r"""(\$(?:\w+|[!?@*$#-]|\{(?:[^{}]|\{\w+\})*\}|\([^)]*\))|`[^`]*`)["']?/+""")
    words |= {prefix.sub(lambda m: m[0] if m[1] in known else "", word) for word in words}

    # Keep whole names with spaces as well as paths in quoted commands, options and lists.
    pieces = set()
    for word in words:
        for part in (word, *_inner_words(word)):
            pieces.add(part)
            for value in re.split(r"""['"`=:,;@()]+""", part):
                pieces.add(value)
                pieces.update(value.split())
    pieces |= {part[2:] for part in pieces if re.match(r"^-[a-zA-Z]/", part)}
    # In quotes these are left for a second shell to fill in.
    pieces = {re.sub(r"^(?:~|\$HOME|\$\{HOME\})(?=/)", lambda _: str(user), piece) for piece in pieces}
    paths = (expand_path(piece, home) for piece in pieces if piece and "\0" not in piece)
    _check_paths(paths, home, f"commands entry {position}", extra, bases)


def check_terminal(rules: ToolRules, home: Path, extra: tuple[Path, ...] = (), cwd: object = None) -> None:
    """At connect and gmail check, once the profile that runs the mail is known."""
    if rules.scripts:
        _check_paths((expand_path(rule.path, home) for rule in rules.scripts), home, "scripts", extra)
    for position, command in enumerate(rules.commands, 1):
        _check_command(command, home, position, extra, cwd)


def _terminal(args: Mapping[str, object], rules: ToolRules, request_id: str, hermes_home: Path, cwd: object) -> str | None:
    if option := _surplus(args, {"command", "timeout"}):
        return f"For email the terminal takes only command and timeout, not {option}."
    command = args.get("command")
    command = command.strip(" ") if isinstance(command, str) else ""
    for position, listed in enumerate(rules.commands, 1):
        if command == listed:
            _check_command(command, hermes_home, position, cwd=cwd)
            return None
    # The shell fills in $HERMES_HOME. The name stays a visible placeholder here, so nothing else can use a $.
    plain, filled = re.subn(
        r"""^(python3 +["]?)\$(?:HERMES_HOME|\{HERMES_HOME\})(?=/)""", r"\1/HERMES_HOME", command)
    if not SIMPLE_COMMAND_RE.fullmatch(plain):
        return ("For email the terminal runs one simple command: no line breaks, pipes, ;, &, redirections, variables "
                "or wildcards. Put arguments that need such characters in single quotes.")
    program, *words = shlex.split(plain)
    script = words[0] if words else ""
    if filled:
        if not re.match('python3 +"', plain) and re.search(r"[\s*?\[]", str(hermes_home)):
            return 'Put the script path with $HERMES_HOME in double quotes.'
        script = f"{hermes_home}{script.removeprefix('/HERMES_HOME')}"
    rule = _script_rule(script, rules.scripts, hermes_home) if program == "python3" else None
    if rule is None:
        scripts = (shlex.quote(str(expand_path(rule.path, hermes_home))) for rule in rules.scripts)
        allowed = [*sorted(rules.commands), *(f"python3 {path} ..." for path in scripts)]
        return f"For email the terminal runs only: {'; '.join(allowed) or 'nothing'}."
    _check_paths({Path(script), expand_path(rule.path, hermes_home)}, hermes_home, "scripts")
    if rule.request_id_flag and not _has_request_id(words[1:], rule.request_id_flag, request_id):
        return f"Run the script with {rule.request_id_flag} {request_id}, exactly once."
    return None


def _script_rule(script: str, scripts: Iterable[ScriptRule], hermes_home: Path) -> ScriptRule | None:
    if not Path(script).is_absolute():  # it would depend on the folder the terminal happens to be in
        return None
    return next((rule for rule in scripts
                 if Path(script).resolve() == expand_path(rule.path, hermes_home).resolve()), None)


def _has_request_id(words: list[str], flag: str, request_id: str) -> bool:
    """argparse also takes a shortened flag, and the last one counts, so there must be no other that could mean it."""
    words = words[:words.index("--")] if "--" in words else words
    names = [word.partition("=")[0] for word in words]
    meant = [at for at, name in enumerate(names) if len(name) > 2 and flag.startswith(name)]
    if len(meant) != 1 or names[meant[0]] != flag:
        return False
    at = meant[0]
    return words[at] == f"{flag}={request_id}" or words[at:at + 2] == [flag, request_id]


# -- browser_exec -------------------------------------------------------------

_MODULES = ("json", "re", "time", "math", "html", "datetime", "urllib.parse")
_FORBIDDEN = frozenset({
    # Python itself
    "open", "exec", "eval", "compile", "__import__", "input", "globals", "locals", "vars", "breakpoint", "getattr",
    "setattr", "delattr",
    # The browser helpers bring these along without an import.
    "os", "sys", "subprocess", "socket", "shutil", "importlib", "builtins", "pathlib", "Path",
    # A helper that hands a file of this machine to a web page
    "upload_file"})
_NAVIGATION = frozenset({"goto_url", "new_tab", "http_get"})
_GAP = "\ufffc"  # stands for a part of a text that is only known when the code runs

_JOINED_RE = re.compile(r"""['"`]\s*\+\s*['"`]""")
_ESCAPE_RE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u\{?([0-9a-fA-F]{4,5})\}?)")
_SECRETS_RE = re.compile(
    # JavaScript: x.cookie and x["cookie"], but not the .cookie-banner that a page wants clicked away
    r"""[\w$)\]]\s*\??\.\s*cookie\b(?![-\w])|\[\s*['"`]\s*cookie\b|\{\s*cookie\s*[,}:]"""
    r"|\b(?:cookieStore|localStorage|sessionStorage|indexedDB|caches\.\w|showOpenFilePicker|showSaveFilePicker)"
    r"|\.download\s*=|setAttribute\(\s*['\"`]download"
    # The devtools protocol
    r"|\b(?:Storage|DOMStorage|IndexedDB|CacheStorage|FileSystem|IO|Browser)\.[a-zA-Z]|\b(?:Network|Page)\.\w*Cookie"
    r"|\bPage\.setDownload|\.setFileInputFiles")
_HIDING_RE = re.compile(r"\beval\s*\(|\batob\s*\(|\bFunction\s*\(")
_SCHEME_RE = re.compile(r"\b([a-z][a-z0-9+.-]*):/|\b(view-source|javascript):", re.IGNORECASE)
_URL_RE = re.compile(r"""\bhttps?:[/\\]*([^/\\?#\s'"`<>)]*)""", re.IGNORECASE)
_IP_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\d)")
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home", ".home.arpa")


def _browser(args: Mapping[str, object], rules: ToolRules) -> str | None:
    if option := _surplus(args, {"code", "session", "timeout_s"}):
        return f"For email browser_exec takes only code, session and timeout_s, not {option}."
    code = args.get("code")
    try:
        tree = ast.parse(code if isinstance(code, str) else "")
        problem = _names_problem(tree) or next(
            filter(None, (_text_problem(text, rules.browser_blocked_hosts) for text in _texts(tree))), "")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return "This is not valid Python."
    return f"For email browser_exec does not allow this: {problem}." if problem else None


def _names_problem(tree: ast.AST) -> str:
    modules = {name.partition(".")[0]: name.partition(".")[0] for name in _MODULES}
    modules_used = set()  # ids of the nodes that name a module in order to use something of it
    nodes = list(ast.walk(tree))
    stored = {node.id for node in nodes if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)}
    stored |= {node.arg for node in nodes if isinstance(node, ast.arg)}
    # An ordinary variable may be called html or time, as long as the module of that name is not imported.
    modules = {name: module for name, module in modules.items() if name not in stored}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in _MODULES:
                    return f"import of {alias.name}"
                modules[alias.asname or alias.name.partition(".")[0]] = (
                    alias.name if alias.asname else alias.name.partition(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                full = f"{node.module}.{alias.name}"
                if node.level or full not in _MODULES and not _public(node.module, alias.name):
                    return f"import of {full}"
                name = alias.asname or alias.name
                if full in _MODULES:
                    modules[name] = full
                else:  # datetime is now the class, not the module
                    modules.pop(name, None)

    def module(node: ast.AST) -> str:
        """The module an expression names, or ""."""
        if isinstance(node, ast.Name):
            return modules.get(node.id, "")
        if isinstance(node, ast.Attribute) and node.attr == "parse" and module(node.value) == "urllib":
            return "urllib.parse"
        return ""

    for node in nodes:  # ast.walk goes from the outside in, so x.y comes before x
        if isinstance(node, ast.Attribute):
            used = module(node.value)
            if used:
                modules_used.add(id(node.value))
            if used and not module(node) and not _public(used, node.attr):
                return f"{used}.{node.attr}"
            if node.attr.startswith("__") or not used and node.attr in _FORBIDDEN:
                return node.attr
        if isinstance(node, ast.Name) and (node.id in _FORBIDDEN or node.id.startswith("__")):
            return node.id
        if module(node) and isinstance(getattr(node, "ctx", None), ast.Load) and id(node) not in modules_used:
            return f"{module(node)} without naming what is used of it"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            first = next(iter(node.args), None) or next((word.value for word in node.keywords if word.arg in (
                "url", "method")), None)
            text = _text(first)
            if node.func.id == "cdp" and (text is None or _GAP in text):
                return "cdp with a method that is not written out"
            if node.func.id in _NAVIGATION and text and text != "about:blank" and not re.match(
                    rf"https?://|{_GAP}", text, re.IGNORECASE):
                return "an address that does not start with http:// or https://"
    return ""


def _public(module: str | None, name: str) -> bool:
    """json.codecs.open or re.enum.sys would lead out of the module."""
    if module not in _MODULES:
        return False
    found = import_module(module)
    return name in getattr(found, "__all__", dir(found)) and not name.startswith("_")


def _text(node: ast.AST | None) -> str | None:
    """The text an expression makes, with a _GAP for what is not written out. None when it is no text."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return node.value if isinstance(node.value, str) else node.value.decode("latin-1")
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(part) or _GAP for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        return None if left is None and right is None else (left or _GAP) + (right or _GAP)
    return None


def _texts(node: ast.AST) -> Iterable[str]:
    """Every text in the code, each as long as it gets, and those inside its gaps."""
    text = _text(node)
    if text is not None:
        yield text
    for child in ast.iter_child_nodes(node):
        if text is None or _text(child) is None:
            yield from _texts(child)


def _text_problem(text: str, blocked: Iterable[str]) -> str:
    text = _ESCAPE_RE.sub(lambda found: chr(int(found[1] or found[2], 16)), text)
    text = _JOINED_RE.sub("", unicodedata.normalize("NFKC", text).replace("\u3002", "."))
    if _SECRETS_RE.search(text):
        return "cookies, stored data, downloads or files of the browser"
    if _HIDING_RE.search(text):
        return "code that is put together while it runs"
    if any((scheme[1] or scheme[2]).lower() not in ("http", "https") for scheme in _SCHEME_RE.finditer(text)):
        return "an address that does not start with http:// or https://"
    lower = text.lower()
    if host := next((host for host in blocked if re.search(rf"(?<![\w-]){re.escape(host)}(?![\w-])", lower)), ""):
        return f"the site {host}"
    if any(_is_local(host) for host in _IP_RE.findall(text)) or re.search(r"\blocalhost\b", lower):
        return "an address in the local network"
    for match in _URL_RE.finditer(text):
        host = match[1]
        if not host and match.end() == len(text):  # only a prefix, for example to compare with
            continue
        if _GAP in host:
            return "a web address whose host is not written out"
        if "@" in host or _is_local(host):
            return "an address in the local network, or one with a user name in it"
    return ""


def _is_local(host: str) -> bool:
    """Whether a host, as written in an address, is not a public one. Never looks a name up."""
    host = re.sub(r":\d*$", "", host).lower().rstrip(".")
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        try:  # browsers also read 2130706433, 0x7f.1 and 127.1 as addresses
            address = ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, ValueError):
            return "." not in host or "%" in host or host.endswith(_LOCAL_SUFFIXES)
    return not (getattr(address, "ipv4_mapped", None) or address).is_global
