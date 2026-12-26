"""Safety policy: decide whether one agent action (shell, read, write) may proceed.

This is a guardrail against mistakes and prompt-injected sloppiness, not a sandbox. It
parses command text; it cannot see what a script file, an alias or a binary will do.
"""

from __future__ import annotations

import base64
import os
import re
import shlex
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from itertools import takewhile
from pathlib import Path

_CI = sys.platform in ("win32", "darwin")  # case-insensitive filesystems
_NULL = {"/dev/null", "nul", "$null", "/dev/stdout", "/dev/stderr", "con"}
_SECRET_NAMES = (".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.pfx", "*.p12")
_SAFE_ENV = (".example", ".sample", ".template")
_HOME_SECRETS = (".ssh", ".aws", ".gnupg", ".config/gcloud", ".azure", ".kube",
                 ".docker/config.json", ".netrc", ".npmrc", ".pypirc", ".config/gh",
                 ".git-credentials", ".codex/auth.json", ".claude/.credentials.json",
                 ".local/share/opencode/auth.json", ".gemini/oauth_creds.json")
_LOST = Path(os.sep + "greenlatch-unknown-cwd")  # stands in for a working dir we cannot work out
_CD = {"cd", "chdir", "set-location", "sl", "pushd", "popd"}
_SUBST = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^']*)'|\"([^\"]*)\"|\\?([^\s;|&<>()'\"]+))")
_BLOCKED = {"sudo", "doas", "runas", "diskpart", "shutdown", "reboot", "poweroff"}
_RM = {"rm", "rmdir", "rd", "del", "erase", "ri", "remove-item"}
_SH = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_INTERP = _SH | {"python", "python3", "py", "perl", "ruby", "node", "deno", "php", "iex",
                 "invoke-expression", "powershell", "pwsh", "cmd", "source", "."}
_RUN_DL = "Do not run downloaded code directly; download it, review it, then run it."
_RM_MSG = "Recursive delete may hit root, .git, home or an unknown path; name a safe one."
_COPY = {"cp", "mv", "install", "copy-item", "move-item", "copy", "move"}
_MOVE = {"mv", "move-item", "move"} | _RM
_WRITE = {"touch", "truncate", "tee", "set-content", "add-content", "out-file", "new-item"}
_DL = {"curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod"}
_DL_RE = re.compile(r"\b(" + "|".join(_DL) + r")\b", re.I)
_SKIP = {"env", "nohup", "time", "command", "exec", "builtin", "xargs", "then", "do", "else",
         "if", "while", "!", "{", "timeout", "nice", "stdbuf", "setsid", "busybox"}
_PUBLISH = {("npm", "publish"), ("pnpm", "publish"), ("yarn", "publish"), ("twine", "upload"),
            ("cargo", "publish"), ("gh", "release", "create"), ("gh", "repo", "delete")}
_BOMB = re.compile(r":\s*\(\s*\)\s*\{[^}]*:\s*\|\s*:[^}]*&|%0\s*\|\s*%0")
_ASSIGN = re.compile(r"^\w+=")
_WORD_EQ = re.compile(r"^(--?[\w-]+|\w+)=(.*)$", re.S)


@dataclass(frozen=True)
class Rules:
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    frozen: tuple[str, ...] = ()


class _Redir(str):
    """A real (unquoted) output redirect; its target is the next token."""


class _Heredoc(str):
    """`<<WORD`; the body, dash, quoted flags are filled in by the splitter."""


# ---- globs ----

@lru_cache(maxsize=256)
def _compile(globs: tuple[str, ...]) -> re.Pattern:
    alternatives = []
    for glob in globs:
        parts, parsed = glob.replace("\\", "/").split("/"), ""
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            if part == "**":
                parsed += ".*" if last else "(?:[^/]+/)*"
                continue
            depth = 0
            for ch in part:
                if ch == "*":
                    parsed += "[^/]*"
                elif ch == "?":
                    parsed += "[^/]"
                elif ch == "{":
                    parsed, depth = parsed + "(?:", depth + 1
                elif ch == "}" and depth:
                    parsed, depth = parsed + ")", depth - 1
                elif ch == "," and depth:
                    parsed += "|"
                else:
                    parsed += re.escape(ch)
            parsed += ")" * depth + ("" if last else "/")
        alternatives.append(parsed)
    return re.compile("|".join(f"(?:{a})" for a in alternatives) or "(?!)", re.DOTALL)


def matches(path: str, globs: Iterable[str]) -> bool:
    """`**` spans any depth (including none), `*` stays inside one segment; braces expand."""
    return _compile(tuple(globs)).fullmatch(path.replace("\\", "/")) is not None


# ---- paths -------------------------------------------------------------------------

def _f(p) -> Path:
    s = str(p)
    return Path(s.casefold() if _CI else s)


def _in(p: Path, base: Path) -> bool:
    return _f(p).is_relative_to(_f(base))


def _abs(raw: str, base: Path, shell: bool) -> Path:
    """Resolve `raw` against `base`; only shell words get $VAR expansion."""
    raw = os.path.expanduser(raw)
    if shell:
        raw = os.path.expandvars(raw)
    if os.name == "nt":  # Git Bash spellings: /tmp/x and /c/Users/x
        if re.match(r"/tmp(/|$)", raw):
            raw = tempfile.gettempdir() + raw[4:]
        elif m := re.match(r"/([a-zA-Z])(/|$)", raw):
            raw = f"{m[1]}:/" + raw[3:]
    p = Path(raw)
    try:
        return (p if p.is_absolute() else base / p).resolve()  # follows symlinks/junctions
    except (OSError, ValueError, RuntimeError):
        return Path(os.path.abspath(base / p))


def _tmp() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def _secret(raw: str, root: Path, cwd: Path | None = None) -> str | None:
    """`cwd` is set for shell words, None for literal read/write paths."""
    m = _WORD_EQ.match(raw) if cwd else None
    p = m.group(2) if m else raw
    if not p or (p.startswith("-") and not m):
        return None
    r = _abs(p, cwd or root, cwd is not None)
    names = [r.name] + ([] if re.search(r"\s", p) else [re.split(r"[\\/]", p.rstrip("\\/"))[-1]])
    hit = any(fnmatchcase(n.casefold(), g) and not n.casefold().endswith(_SAFE_ENV)
              for n in names for g in _SECRET_NAMES)
    if not hit:
        home = Path.home()
        hit = any(_in(r, h / s) for h in {home, home.resolve()} for s in _HOME_SECRETS)
    msg = f"`{p}` looks like a credential file; do not touch it, ask the user for the value."
    return msg if hit else None


def _write_reason(raw: str, root: Path, rules: Rules, source: bool = False,
                  cwd: Path | None = None) -> str | None:
    """`source`: the path is only removed or moved away, so being outside root is fine."""
    if raw.casefold() in _NULL:
        return None
    if cwd and not source and "$" in os.path.expandvars(raw):
        return f"`{raw}` uses an unresolvable variable; write to an explicit path in the workspace."
    p = _abs(raw, cwd or root, cwd is not None)
    if not _in(p, root):
        if source or _in(p, _tmp()):
            return None
        return f"`{raw}` is outside the workspace; write inside it or in the temp dir."
    rel = _f(p).relative_to(_f(root))
    own = rel.parts[:1] == (".greenlatch",) or rel.parts == ("greenlatch.toml",)
    if ".git" in rel.parts or own:
        return ("`.git/`, `.greenlatch/` and `greenlatch.toml` are off limits; "
                "use git commands or ask the user.")  # fmt: skip
    if p.exists() and matches(rel.as_posix(), [g.casefold() if _CI else g for g in rules.frozen]):
        return f"`{raw}` is frozen by policy; ask the user before changing it."
    return None


# ---- shell parsing -----------------------------------------------------------------

def _split(s: str):
    """Return ([(tokens, piped_to_next)], nested command strings). Raises ValueError if unbalanced.

    Backslashes stay literal (Windows paths); only \\" is unescaped inside double quotes.
    """
    segs, subs, toks, w, pending = [], [], [], [], []
    started, q, i, n = False, None, 0, len(s)

    def word():
        nonlocal started
        if started or w:
            toks.append("".join(w))
        w.clear()
        started = False

    def seg(piped):
        word()
        if toks:
            segs.append((toks[:], piped))
            toks.clear()

    while i < n:
        c = s[i]
        if q != "'" and (s.startswith(("$(", "<(", ">("), i) or c == "`"):
            if c == "`":
                j = s.find("`", i + 1)
            else:
                depth, j = 0, i + 1
                for j in range(i + 1, n):
                    depth += (s[j] == "(") - (s[j] == ")")
                    if depth == 0:
                        break
                else:
                    j = -1
            if j < 0 or (c != "`" and s[j] != ")"):
                raise ValueError("unbalanced substitution")
            subs.append(s[i + (1 if c == "`" else 2):j])
            w.append(s[i:j + 1])
            started, i = True, j + 1
            continue
        if q:
            if c == q:
                q = None
            elif q == '"' and c == "\\" and s[i + 1:i + 2] == '"':
                w.append('"')
                i += 1
            else:
                w.append(c)
        elif c in "'\"":
            q, started = c, True
        elif (m := _HEREDOC.match(s, i)) and not s.startswith("<<<", i):
            word()
            h = _Heredoc(m[2] or m[3] or m[4])
            h.dash, h.quoted, h.body = bool(m[1]), m.lastindex in (2, 3), ""
            toks.append(h)
            pending.append(h)
            i = m.end()
            continue
        elif c in " \t\r<{}" and not (c in "{}" and w and w[-1] == "$"):
            word()
        elif c in "\n;()":
            seg(False)
            if c == "\n" and pending:  # skip heredoc bodies; they hang off their `<<WORD` token
                i += 1
                for h in pending:
                    lines = []
                    while i < n:
                        end = s.find("\n", i)
                        line, i = s[i:n if end < 0 else end].rstrip("\r"), n if end < 0 else end + 1
                        if (line.lstrip("\t") if h.dash else line) == h:
                            break
                        lines.append(line)
                    h.body = "\n".join(lines)
                pending.clear()
                continue
        elif s.startswith(("&&", "||"), i):
            seg(False)
            i += 1
        elif c == "|":
            seg(True)
        elif c == "&":
            if s[i + 1:i + 2] != ">":
                seg(False)
        elif c == ">":
            if "".join(w).isdigit():
                w.clear()
            word()
            i += 1 + (s[i + 1:i + 2] == ">")
            if s[i:i + 1] == "&":  # fd duplication such as 2>&1
                i += 1
                while s[i:i + 1].isdigit():
                    i += 1
            else:
                toks.append(_Redir(">"))
            continue
        else:
            w.append(c)
        i += 1
    if q:
        raise ValueError("unbalanced quote")
    seg(False)
    return segs, subs


def _fallback(s: str):
    parts = re.split(r"&&|\|\||[;|&\n]", s)
    subs = [a or b for a, b in _SUBST.findall(s)]
    return [([t.strip("'\"") for t in p.split()], False) for p in parts if p.strip()], subs


def _name(t: str) -> str:
    if len(t) < 2 or t.startswith(("$(", "`", "<(")):
        return t
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", re.split(r"[\\/]", t)[-1].lower())


def _command(words: list[str]):
    """Skip env assignments and wrapper commands; return (name, args, args_come_from_stdin)."""
    i, dyn = 0, False
    while i < len(words):
        n = _name(words[i])
        if not (_ASSIGN.match(words[i]) or n in _SKIP):
            break
        dyn |= n == "xargs"
        i += 1
        while n in _SKIP and i < len(words) and words[i].startswith("-"):
            arg = words[i + 1:i + 2]  # nice -n 10, timeout -s KILL: the option's argument
            i += 1 + (words[i] in ("-n", "-k", "-s") and arg != [] and arg[0][:1] != "-")
        if n == "timeout" and i < len(words) and re.fullmatch(r"[\d.]+[smhd]?", words[i]):
            i += 1
    return (_name(words[i]), words[i + 1:], dyn) if i < len(words) else ("", [], dyn)


def _nested(name: str, args: list[str]) -> list[str]:
    if name == "wsl":
        rest = next((args[k + 1:] for k, a in enumerate(args) if a in ("--", "-e", "--exec")), None)
        while rest is None and args and args[0].startswith("-"):
            args = args[2 if args[0] in ("-d", "-u", "--distribution", "--user") else 1:]
        return [shlex.join(args if rest is None else rest)]
    for i, a in enumerate(args):
        low = a.lower()
        if name in _SH | {"su"} and re.fullmatch(r"-[a-z]*c[a-z]*", a):
            return args[i + 1:i + 2]
        if name in ("powershell", "pwsh"):
            if len(low) > 1 and "-command".startswith(low):
                return [" ".join(args[i + 1:])]
            if len(low) > 1 and "-encodedcommand".startswith(low):
                try:
                    return [base64.b64decode(args[i + 1]).decode("utf-16-le")]
                except (ValueError, IndexError):
                    return []
        if name == "cmd" and low in ("/c", "/k"):
            return [" ".join(args[i + 1:])]
    return [" ".join(args)] if name == "eval" else []


# ---- destructive command checks ----------------------------------------------------

def _recursive(name: str, args: list[str]) -> bool:
    for a in args:
        low = a.lower()
        if (low == "--recursive" or re.fullmatch(r"-r(e(c(u(r(se?)?)?)?)?)?", low)
                or (re.fullmatch(r"-[a-z]{1,4}", low) and "r" in low)
                or (name != "rm" and low == "/s")):
            return True
    return False


def _bad_delete(t: str, root: Path, cwd: Path) -> bool:
    if re.search(r"\$|%\w+%|`", t):
        return True
    m = re.search(r"[*?\[]", t)
    if m:  # a glob only matters from the first component that contains it
        t = t[:max(t.rfind("/", 0, m.start()), t.rfind("\\", 0, m.start())) + 1]
        t = t or "."  # a bare glob acts on the working dir
    p = _abs(t, cwd, True)
    if _in(Path.home().resolve(), p):  # home itself or one of its parents
        return True
    if _in(p, root):
        return p == root or ".git" in _f(p).relative_to(_f(root)).parts
    tmp = _tmp()
    return not (_in(p, tmp) and p != tmp and not _in(root, p))


def _git(args: list[str]) -> str | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    sub, a = (args[i], args[i + 1:]) if i < len(args) else ("", [])

    def short(ch):
        return any(re.fullmatch(rf"-[a-zA-Z]*{ch}[a-zA-Z]*", x) for x in a)

    if "--no-verify" in a:
        return "Do not skip git hooks with --no-verify; fix what the hook reports."
    cfg = (a if sub == "config" else []) + [args[k + 1] for k in range(i - 1) if args[k] == "-c"]
    bad = (
        any(re.match(r"(core\.(hookspath|fsmonitor|sshcommand)|alias\.)", x, re.I) for x in cfg)
        or sub == "update-ref"
        or (sub == "stash" and a[:1] in (["drop"], ["clear"]))
        or (sub == "reflog" and "expire" in a)
        or (sub == "gc" and any(x.startswith("--prune=now") for x in a))
        or (sub == "worktree" and a[:1] == ["remove"] and (short("f") or "--force" in a))
        or (sub == "push" and (short("f") or short("d") or any(
            x.startswith(("--force", "--mirror", "--delete", "+", ":")) for x in args)))
        or (sub == "reset" and "--hard" in a)
        or (sub == "clean" and (short("f") or "--force" in a))
        or (sub == "checkout" and "." in a)
        or (sub == "restore" and "." in a and "--staged" not in a)
        or (sub == "branch" and (short("D") or short("f") or "--force" in a))
        or (sub == "config" and ("--global" in a or "--system" in a))
    )
    msg = f"`git {sub}` like this can destroy work or rewrite history; use a safer form."
    return msg if bad else None


def _danger(name: str, args: list[str], dyn: bool, root: Path, cmd: str, cwd: Path) -> str | None:
    if name in _BLOCKED or name.startswith("mkfs"):
        return f"`{name}` is blocked; ask the user to run it themselves."
    if name in _RM and _recursive(name, args):
        switch = name != "rm" and re.compile(r"/[a-zA-Z?]").fullmatch
        targets = [t for x in args if not (x.startswith("-") or (switch and switch(x)))
                   for t in x.split(",")]
        if (dyn and not targets) or any(_bad_delete(t, root, cwd) for t in targets):
            return _RM_MSG
    exec_rm = any(a in ("-exec", "-execdir") and _name(b) in _RM
                  for a, b in zip(args, args[1:], strict=False))
    if name == "find" and ("-delete" in args or exec_rm):
        paths = list(takewhile(lambda a: not a.startswith(("-", "(", "!")), args)) or ["."]
        # with a name filter, cleaning up at the workspace root is routine
        filtered = any(re.fullmatch(r"-i?(name|path|regex)", a) for a in args)
        if any(_bad_delete(t, root, cwd) for t in paths
               if not (filtered and _abs(t, cwd, True) == root)):
            return _RM_MSG
    if name == "git":
        return _git(args)
    if (name == "dd" and any(re.match(r"of=/dev/(?!null)", a) for a in args)) or (
            name == "format" and any(re.fullmatch(r"[a-zA-Z]:", a) for a in args)):
        return "Writing to a raw device or formatting a drive is blocked."
    words = [name] + [a for a in args if not a.startswith("-")]
    if any(tuple(words[i:i + len(p)]) == p for p in _PUBLISH for i in range(min(3, len(words)))):
        return "Publishing or deleting remote resources is blocked; ask the user to do it."
    if name in _INTERP and any(a.startswith("<(") and _DL_RE.search(a) for a in args):
        return _RUN_DL
    if name in ("iex", "invoke-expression") and _DL_RE.search(cmd):
        return _RUN_DL
    return None


def _stdin_code(name: str, args: list[str]) -> bool:
    """True if this interpreter would run piped-in text as code (not -m/-c/-e/-p or a script)."""
    if name in ("iex", "invoke-expression", "source", "."):
        return True
    safe = any(a in ("-m", "-c", "-e", "-p") or not a.startswith("-") for a in args)
    return "-" in args or "-s" in args or not safe


def _targets(name: str, args: list[str]) -> tuple[list[str], list[str]]:
    """Paths a command writes, and paths it only removes or moves away."""
    pos = [a for a in args if not a.startswith("-")]
    low = [a.lower() for a in args]

    def val(keys):
        return [b for a, b in zip(low, args[1:], strict=False) if a in keys]

    if name in _COPY:
        dest = val(("-t", "-destination")) or pos[-1:]
        return dest, [p for p in pos if p not in dest] if name in _MOVE else []
    if name in _WRITE:
        return val(("-path", "-filepath", "-literalpath")) or pos, []
    if name == "sed" and any(re.fullmatch(r"-[a-z]*i.*|--in-place.*", a) for a in args):
        return pos[1:], []
    return [], pos if name in _RM else []


# ---- entry points ------------------------------------------------------------------

def _shell(cmd: str, root: Path, rules: Rules, destructive: bool, depth: int = 0,
           cwd: Path | None = None) -> str | None:
    if depth > 4:
        return "Command nesting is too deep to inspect; run the steps separately."
    try:
        segs, subs = _split(cmd)
    except ValueError:
        segs, subs = _fallback(cmd)
    cwd = cwd or root
    for sub in subs:
        if r := _shell(sub, root, rules, destructive, depth + 1, cwd):
            return r
    dl = False
    for toks, piped in segs:
        words, outs, heres, it = [], [], [], iter(toks)
        for t in it:
            if isinstance(t, _Redir):
                outs.append(next(it, ""))
            elif isinstance(t, _Heredoc):
                heres.append(t)
            else:
                words.append(t)
        name, args, dyn = _command(words)
        dests, srcs = _targets(name, args)
        for t in words + outs:
            if r := _secret(t, root, cwd):
                return r
        for t, src in [(t, False) for t in outs + dests] + [(t, True) for t in srcs]:
            if r := _write_reason(t, root, rules, src, cwd):
                return r
        if destructive:
            if (dl and name in _INTERP and _stdin_code(name, args)) or (
                    name.startswith(("$(", "`")) and _DL_RE.search(name)):
                return _RUN_DL
            dl = piped and (dl or name in _DL)
            if r := _danger(name, args, dyn, root, cmd, cwd):
                return r
        inner = _nested(name, args)
        for h in heres:  # a heredoc feeding a shell is a script; otherwise only $(...) in it runs
            if name in _SH and not inner:
                inner.append(h.body)
            elif not h.quoted:
                inner += [a or b for a, b in _SUBST.findall(h.body)]
        for text in inner:
            if r := _shell(text, root, rules, destructive, depth + 1, cwd):
                return r
        if name in _CD:
            target = next((a for a in args if not a.startswith("-") or a == "-"), "~")
            lost = name == "popd" or target == "-" or "$" in os.path.expandvars(target)
            cwd = _LOST if lost else _abs(target, cwd, True)
    return None


def decide(kind: str, value: str, root: Path, rules: Rules = Rules()) -> str | None:
    """Return None to allow, or a one-sentence reason telling the agent what to do instead."""
    root = Path(root).resolve()
    if kind in ("read", "write"):  # literal paths: `$slug.tsx` is a file name, not a variable
        return _secret(value, root) or (
            _write_reason(value, root, rules) if kind == "write" else None)
    if kind != "shell":
        return f"Unknown action kind {kind!r}."
    for pat in rules.deny:
        try:
            if re.search(pat, value):
                return ("A deny rule in greenlatch.toml blocks this command; "
                        "choose a different approach.")  # fmt: skip
        except re.error:
            continue
    destructive = not any(re.fullmatch(a, value) for a in rules.allow)
    if destructive and _BOMB.search(value):
        return "Fork bombs are blocked."
    return _shell(value, root, rules, destructive)


_G = r"\bgit(?:\s+(?:-[Cc]\s+\S+|--\S+|-\S))*\s+"  # `git`, then global options
# Git state the unattended loop owns; a stash pop can drop the user's own stash.
LOOP_OWNED = re.compile(
    _G + r"(?:stash\b(?!\s+(?:list|show)\b)|push\b|worktree\b|switch\b|checkout\s+-[bB]\b"
    r"|config\b(?!\s+(?:--get\S*|--list|-l)\b))"
)
LOOP_OWNED_REASON = (
    "greenlatch manages branches, commits and stashes during a run; just edit files."
)


_CHECKOUT = re.compile(_G + r"checkout\b([^;&|\n]*)")


_SWITCHING = {
    "-", "-b", "-B", "-d", "-t", "--orphan", "--detach", "--track", "--no-track", "--guess",
}  # fmt: skip


def _git_out(base: Path, *args: str) -> bytes | None:
    """Stdout of git run without a shell and with a short limit; None when git cannot answer."""
    import subprocess

    try:
        done = subprocess.run(
            ["git", "-C", str(base), *args], capture_output=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode in (0, 1) else None


def _switches_branch(command: str, root: Path | None) -> bool:
    """A `git checkout` other than restoring paths, optionally from one commit."""
    base = Path(root) if root else Path.cwd()

    def is_commit(word: str) -> bool | None:
        out = _git_out(base, "rev-parse", "--verify", "--quiet", f"{word}^{{commit}}")
        return None if out is None else bool(out.strip())

    def is_path(word: str) -> bool:
        return (base / word).exists() or bool(_git_out(base, "ls-files", "-z", "--", word))

    for match in _CHECKOUT.finditer(command):
        try:
            args = shlex.split(match.group(1))
        except ValueError:
            return True
        before, _, after = _partition(args)
        if any(a in _SWITCHING or a.startswith(("--orphan", "--track")) for a in before):
            return True
        words = [a for a in before if not a.startswith("-")]
        if "--" in args:  # `git checkout other --` still switches branch
            if not after or len(words) > 1 or (words and not is_commit(words[0])):
                return True
        elif words:
            first = is_commit(words[0])
            if first is None:
                return True
            paths = words[1:] if first else words
            if not paths or not all(is_path(w) for w in paths):
                return True
    return False


def _partition(args: list[str]) -> tuple[list[str], bool, list[str]]:
    if "--" not in args:
        return args, False, []
    at = args.index("--")
    return args[:at], True, args[at + 1 :]


def loop_owned(command: str, root: Path | None = None) -> str | None:
    """Extra rule for agents inside a run: why this git command is not theirs, or None."""
    if LOOP_OWNED.search(command) or _switches_branch(command, root):
        return LOOP_OWNED_REASON
    return None
