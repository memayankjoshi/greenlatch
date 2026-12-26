# ruff: noqa: E501
"""`greenlatch init` / `greenlatch remove`: write and undo host configuration, merging into the user's files."""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path, PureWindowsPath

HOSTS = ("claude", "codex", "agy", "opencode")
SKILL_DIR = {"claude": ".claude/skills/greenlatch", "codex": ".agents/skills/greenlatch",
             "agy": ".agents/skills/greenlatch", "opencode": ".agents/skills/greenlatch"}  # fmt: skip
BLOCK = """<!-- greenlatch:start -->
## greenlatch
- Verify with the greenlatch `check` tool (or `greenlatch run`); never claim done on your own word.
- Never weaken or delete a test to make a check pass, and do not edit greenlatch.toml.
- If you cannot finish, end with `GREENLATCH: BLOCKED <reason>`.
- A greenlatch denial says what to do instead; do that.
<!-- greenlatch:end -->
"""
TOML_START, TOML_END = "# greenlatch:start", "# greenlatch:end"


def _asset(name: str) -> str:
    return resources.files("greenlatch").joinpath("assets", name).read_text(encoding="utf-8")


def _read(p: Path) -> str:
    return p.read_bytes().decode("utf-8")


def _write(p: Path, text: str) -> None:
    p = p.resolve() if p.is_symlink() else p  # write through a link, never replace it
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def _backup(p: Path) -> None:
    b = p.with_name(p.name + ".greenlatch-backup")
    if p.exists() and not b.exists():
        b.write_bytes(p.read_bytes())


def _prune(root: Path, p: Path) -> None:
    for d in p.parents:
        if d == root or not d.is_dir() or any(d.iterdir()):
            return
        d.rmdir()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _stamp(body: str, comment: str) -> str:
    """Append a line holding a hash of the body: proof later that greenlatch wrote this file, unedited."""
    body += "" if body.endswith("\n") else "\n"
    return body + comment.format("greenlatch:sha=" + _sha(body)) + "\n"


def _owned(text: str) -> bool:
    text = text.replace("\r\n", "\n")  # git may have checked it out with Windows line endings
    body, _, last = text.rstrip("\n").rpartition("\n")
    m = re.search(r"greenlatch:sha=([0-9a-f]{16})", last)
    return bool(m) and _sha(body + "\n") == m.group(1)


def _runs(v, *tail: str) -> bool:
    """Does this hook/server entry run greenlatch with these trailing words (e.g. `hook claude`, `mcp`)?"""
    cmd = v.get("command") if isinstance(v, dict) else None
    words = [cmd] if isinstance(cmd, str) else list(cmd or [])
    words += list(v.get("args") or []) if isinstance(v, dict) else []
    toks = [t for w in words if isinstance(w, str) for t in w.replace('"', " ").split()]
    return toks[-len(tail) :] == list(tail) and any(PureWindowsPath(t).stem == "greenlatch" for t in toks)


def _argv() -> tuple[list[str], str]:
    if shutil.which("greenlatch"):
        return ["greenlatch"], "greenlatch (found on PATH, so committed files stay portable)"
    from .hosts import greenlatch_command

    argv = greenlatch_command()
    return (
        argv,
        f"{sys.executable} (greenlatch is not on PATH; this path is machine-specific, do not commit it)",
    )


def _win(argv: list[str]) -> str:
    line = subprocess.list2cmdline(argv)
    return f'"{line}"' if '"' in line else line  # cmd /C strips the outer pair of quotes


def _guarded(fn):
    """A file that cannot be read or written becomes a line in the report, not a crash."""

    @functools.wraps(fn)
    def run(root, rel, *args):
        try:
            return fn(root, rel, *args)
        except (OSError, ValueError) as error:
            return f"skipped {rel}: {error}"

    return run


def _snippet(change) -> str:
    snippet: dict = {}
    change(snippet, True)
    return json.dumps(snippet, indent=2)


def _json_edit(root: Path, rel: str, change, add: bool) -> str:
    """change(data, add) mutates the parsed JSON. Odd content: leave the file, show the snippet."""
    p = root / rel
    data: dict = {}
    if p.exists():
        try:
            data = json.loads(_read(p))
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except ValueError:
            return f"skipped {rel}: not plain JSON; add by hand:\n{_snippet(change)}"
    elif not add:
        return f"unchanged {rel}"
    before = copy.deepcopy(data)
    try:
        change(data, add)
    except (ValueError, TypeError, AttributeError, KeyError) as error:
        return f"skipped {rel}: {error}; add by hand:\n{_snippet(change)}"
    if data == before:
        return f"unchanged {rel}"
    b = p.with_name(p.name + ".greenlatch-backup")
    if add:
        clean = copy.deepcopy(before)
        change(clean, False)
        if clean == before:  # no greenlatch content yet: this is the user's original
            _backup(p)
    elif not data and not b.exists() and not p.is_symlink():
        p.unlink()
        _prune(root, p)
        return f"deleted {rel}"
    elif b.exists() and json.loads(_read(b)) == data:
        _write(p, _read(b))  # the original bytes
        b.unlink()
        return f"restored {rel}"
    _write(p, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return f"{'updated' if add else 'cleaned'} {rel}"


def _append(text: str, block: str, nl: str) -> str:
    return text + ("" if not text or text.endswith("\n") else nl) + (nl if text else "") + block


@_guarded
def _text_edit(root: Path, rel: str, block: str, add: bool, start: str, end: str) -> str:
    p = root / rel
    text = _read(p) if p.exists() else ""
    nl = "\r\n" if "\r\n" in text else "\n"
    block = block.replace("\n", nl)
    pat = re.compile(rf"(\r?\n)?{re.escape(start)}.*?{re.escape(end)}(?:\r?\n)?", re.S)
    b = p.with_name(p.name + ".greenlatch-backup")
    if add:
        new = (
            pat.sub(lambda m: (m.group(1) or "") + block, text, 1)
            if start in text
            else _append(text, block, nl)
        )
        if new == text:
            return f"unchanged {rel}"
        if start not in text:  # never back up greenlatch's own content
            _backup(p)
        _write(p, new)
        return f"{'updated' if text else 'created'} {rel}"
    if start not in text:
        return f"unchanged {rel}"
    if b.exists() and _append(_read(b), block, nl) == text:
        new = _read(b)  # exactly what init made: restore the original bytes
        b.unlink()
    else:
        new = pat.sub(lambda m: m.group(1) or "", text, 1)  # keep one newline: no lines join
    if new.strip() or b.exists() or p.is_symlink():
        _write(p, new)
        return f"cleaned {rel}"
    p.unlink()
    _prune(root, p)
    return f"deleted {rel}"


def _md(root: Path, rel: str, add: bool) -> str:
    return _text_edit(root, rel, BLOCK, add, "<!-- greenlatch:start -->", "<!-- greenlatch:end -->")


@_guarded
def _file(root: Path, rel: str, content: str, add: bool) -> str:
    """A file greenlatch owns outright. Only ever replaces or deletes a copy it wrote and nobody edited."""
    p = root / rel
    text = _read(p) if p.exists() else None
    if add:
        if text is not None and not _owned(text):
            return f"skipped {rel}: exists and is not greenlatch's"
        if text == content:
            return f"unchanged {rel}"
        _write(p, content)
        return f"{'updated' if text else 'wrote'} {rel}"
    if text is None:
        return f"unchanged {rel}"
    if not _owned(text):
        return f"kept {rel}: not written by greenlatch, or edited since"
    p.unlink()
    _prune(root, p)
    return f"deleted {rel}"


def _nest(data: dict, path: tuple[str, ...], value, add: bool, ok) -> None:
    """Set (add) or pop (remove) data[path]; ok(existing) says whether an existing entry is greenlatch's."""
    chain = [data]
    for k in path[:-1]:
        nxt = chain[-1].get(k)
        if nxt is not None and not isinstance(nxt, dict):
            raise ValueError(f"{k!r} is not an object")
        if nxt is None:
            if not add:
                return
            nxt = chain[-1][k] = {}
        chain.append(nxt)
    old = chain[-1].get(path[-1])
    if old is not None and not ok(old):
        if add:
            raise ValueError(f"a different {path[-1]!r} entry already exists")
        return
    if add:
        chain[-1][path[-1]] = value
        return
    chain[-1].pop(path[-1], None)
    for parent, k in zip(reversed(chain[:-1]), reversed(path[:-1]), strict=True):
        if parent[k]:
            break
        del parent[k]


def _hooks(data: dict, host: str, entries: dict, add: bool) -> None:
    """Touch only hook items that run `greenlatch hook <host>`; foreign items and groups stay as they are."""
    hooks = data.get("hooks")
    touched = False
    if hooks is None:
        if not add:
            return
        hooks = data["hooks"] = {}
        touched = True
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' is not an object")
    for event, group in entries.items():
        groups = hooks.get(event)
        if event not in hooks:
            if not add:
                continue
            groups = hooks[event] = []
            touched = True
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{event} is not a list")
        found = False
        for g in list(groups):
            items = g.get("hooks") if isinstance(g, dict) else None
            mine = (
                [i for i, h in enumerate(items) if _runs(h, "hook", host)]
                if isinstance(items, list)
                else []
            )
            if not mine:
                continue
            if add:
                found, items[mine[0]] = True, group["hooks"][0]
            else:
                items[:] = [h for i, h in enumerate(items) if i not in mine]
                touched = True
                if not items:
                    groups.remove(g)
        if add and not found:
            groups.append(group)
        if not groups and touched:
            hooks.pop(event)
    if not hooks and touched:
        data.pop("hooks")


def _toml_block(argv: list[str]) -> str:
    return (f"{TOML_START}\n[mcp_servers.greenlatch]\ncommand = {json.dumps(argv[0])}\n"
            f"args = {json.dumps(argv[1:] + ['mcp'])}\n{TOML_END}\n")  # fmt: skip


def _codex_toml(root: Path, argv: list[str], add: bool) -> str:
    return _codex_toml_(root, ".codex/config.toml", argv, add)


@_guarded
def _codex_toml_(root: Path, rel: str, argv: list[str], add: bool) -> str:
    p = root / rel
    text = _read(p) if p.exists() else ""
    outside = re.sub(rf"{TOML_START}.*?{TOML_END}\n?", "", text, flags=re.S)
    if add and re.search(r"^\s*\[mcp_servers\.greenlatch[\].]", outside, re.M):
        return f"skipped .codex/config.toml: [mcp_servers.greenlatch] already exists; add by hand:\n{_toml_block(argv)}"
    return _text_edit(root, ".codex/config.toml", _toml_block(argv), add, TOML_START, TOML_END)


def _mcp(root: Path, rel: str, path: tuple[str, ...], server: dict, add: bool) -> str:
    return _json_edit(
        root, rel, lambda d, a: _nest(d, path, server, a, lambda v: _runs(v, "mcp")), add
    )


def _per_host(root: Path, host: str, argv: list[str], add: bool) -> list[str]:
    hook = argv + ["hook", host]
    mcp = argv + ["mcp"]
    out = []
    if host in ("claude", "codex"):
        if host == "claude":
            cmd = {"command": hook[0], "args": hook[1:]}
        else:
            cmd = {"command": shlex.join(hook), "commandWindows": _win(hook)}
        entries = {"PreToolUse": {"matcher": "*", "hooks": [{"type": "command", **cmd, "timeout": 30}]},
                   "Stop": {"hooks": [{"type": "command", **cmd, "timeout": 900}]}}  # fmt: skip
        rel = ".claude/settings.json" if host == "claude" else ".codex/hooks.json"
        out.append(_json_edit(root, rel, lambda d, a: _hooks(d, host, entries, a), add))
    server = {"command": mcp[0], "args": mcp[1:]}
    if host == "claude":
        out.append(_mcp(root, ".mcp.json", ("mcpServers", "greenlatch"), server, add))
    if host == "codex":
        out.append(_codex_toml(root, argv, add))
    if host == "agy":
        line = (_win if sys.platform == "win32" else shlex.join)(hook)
        pre = [{"matcher": ".*", "hooks": [{"type": "command", "command": line, "timeout": 30}]}]
        entry = {"PreToolUse": pre, "Stop": [{"type": "command", "command": line, "timeout": 900}]}

        def ours(v):
            return "greenlatch" in json.dumps(v) and f"hook {host}" in json.dumps(v)

        out.append(
            _json_edit(
                root, ".agents/hooks.json", lambda d, a: _nest(d, ("greenlatch",), entry, a, ours), add
            )
        )
        out.append(_mcp(root, ".agents/mcp_config.json", ("mcpServers", "greenlatch"), server, add))
    if host == "opencode":
        js = _stamp(
            _asset("opencode-plugin.js").replace("__GREENLATCH_COMMAND__", json.dumps(argv)), "// {}"
        )
        out.append(_file(root, ".opencode/plugins/greenlatch.js", js, add))
        path, server = ("mcp", "servers", "greenlatch"), {"type": "local", "command": mcp}
        if (root / "opencode.jsonc").exists():
            snippet = json.dumps({"mcp": {"servers": {"greenlatch": server}}}, indent=2)
            if add:
                out.append(f"skipped opencode.jsonc: it may hold comments; add by hand:\n{snippet}")
        else:
            out.append(_mcp(root, "opencode.json", path, server, add))
    return out


def opencode_plugin_dir(target: Path) -> Path:
    """A plugin package directory using the absolute interpreter, for OPENCODE_CONFIG_CONTENT."""
    from .hosts import greenlatch_command

    target = Path(target)
    code = _asset("opencode-plugin.js").replace("__GREENLATCH_COMMAND__", json.dumps(greenlatch_command()))
    _write(target / "index.js", code)
    _write(
        target / "package.json",
        json.dumps({"name": "greenlatch-opencode", "type": "module", "main": "index.js"}),
    )
    return target


def _guess_check(root: Path) -> str | None:
    pkg = root / "package.json"
    if pkg.exists():
        try:
            test = json.loads(_read(pkg)).get("scripts", {}).get("test", "")
        except (ValueError, AttributeError):
            test = ""
        if test and "no test specified" not in test:
            return "npm test"
    if any((root / n).exists() for n in ("pytest.ini", "tox.ini", "conftest.py")) or (
            (root / "pyproject.toml").exists() and "pytest" in _read(root / "pyproject.toml")):  # fmt: skip
        return "python -m pytest -q"
    if (root / "go.mod").exists():
        return "go test ./..."
    if (root / "Cargo.toml").exists():
        return "cargo test"
    if (root / "Makefile").exists() and re.search(r"^test\s*:", _read(root / "Makefile"), re.M):
        return "make test"
    return None


def _starter(root: Path) -> str:
    if (root / "greenlatch.toml").exists():
        return "unchanged greenlatch.toml"
    guess = _guess_check(root)
    check = (
        f'test = "{guess}"'
        if guess
        else '# test = "your test command"  # no test command found; fill this in'
    )
    _write(
        root / "greenlatch.toml",
        f"""# greenlatch.toml: what "done" means here. greenlatch runs these itself; the agent's word is never evidence.
[checks]
{check}

# [limits]
# attempts = 3        # tries before giving up
# minutes = 60

# [policy]
# deny = ['git\\s+push']       # regexes for commands to block
# frozen = ["docs/spec.md"]   # extra paths the agent may not change
""",
    )
    return "created greenlatch.toml" + ("" if guess else " (no test command found, [checks] is empty)")


def _skill() -> str:
    return _stamp(_asset("SKILL.md"), "<!-- {} -->")


def init(root: Path, hosts: list[str]) -> list[str]:
    root = Path(root).resolve()
    bad = [h for h in hosts if h not in HOSTS]
    if bad:
        raise ValueError(f"unknown host {bad[0]!r}; choose from {', '.join(HOSTS)}")
    argv, why = _argv()
    out = [f"hook command: {why}", _starter(root)]
    for host in hosts:
        out += _per_host(root, host, argv, True)
        out.append(_file(root, SKILL_DIR[host] + "/SKILL.md", _skill(), True))
    out.append(_md(root, "AGENTS.md", True))
    claude_md = root / "CLAUDE.md"
    if claude_md.exists():
        try:
            imports = "@AGENTS.md" in _read(claude_md)
        except ValueError:
            imports = False
        if not imports:
            out.append(_md(root, "CLAUDE.md", True))
    return out


def remove(root: Path, hosts: list[str]) -> list[str]:
    root = Path(root).resolve()
    argv, _ = _argv()
    out = []
    for host in hosts:
        # greenlatch may have been installed under either command form; clean by marker, not by value
        out += _per_host(root, host, argv, False)
        skill = SKILL_DIR[host] + "/SKILL.md"
        shared = skill.startswith(".agents") and any(
            h not in hosts and (root / ".agents/skills/greenlatch").exists() and _present(root, h) for h in HOSTS)  # fmt: skip
        out.append(
            f"kept {skill}: another host still uses it" if shared else _file(root, skill, "", False)
        )
    if not any(_present(root, h) for h in HOSTS):
        for rel in ("AGENTS.md", "CLAUDE.md"):
            out.append(_md(root, rel, False))
    return [line for line in out if not line.startswith("unchanged")] or ["nothing to remove"]


def _present(root: Path, host: str) -> bool:
    files = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json",
             "agy": ".agents/hooks.json", "opencode": ".opencode/plugins/greenlatch.js"}  # fmt: skip
    p = root / files[host]
    try:
        return p.exists() and "greenlatch" in _read(p)
    except ValueError:
        return False
