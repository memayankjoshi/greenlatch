"""The verification gate: config, checks run by greenlatch itself, frozen files.

A task is failed until its checks exit 0 in greenlatch's own process; nothing a host says counts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .policy import Rules, matches

TASK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SKIP_DIRS = {
    ".git", ".greenlatch", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
    "target", ".tox", ".nox", "site-packages",
}  # fmt: skip
RUNNER_CONFIG = (
    "conftest.py", "pytest.ini", "tox.ini", "jest.config.*", "vitest.config.*",
    ".mocharc*", "karma.conf.*", "playwright.config.*", "phpunit.xml", ".rspec", ".pytest.ini",
    "pytest.toml", ".pytest.toml", "vitest.workspace.*",
)  # fmt: skip
CANCEL = threading.Event()  # set to stop every running host and check process (Ctrl+C, shutdown)
_EXT = "{js,jsx,ts,tsx,mjs,cjs}"
DEFAULT_FROZEN = (
    "tests/**", "test/**", "spec/**", "**/__tests__/**", "**/__snapshots__/**", "**/*.snap",
    "**/test_*.py", "**/*_test.py", "**/*_test.go", f"**/*.test.{_EXT}", f"**/*.spec.{_EXT}",
    "**/*Test.java", "**/*Tests.java", "**/*_spec.rb", "**/*Test.php", "**/*_test.rs",
    *(f"**/{name}" for name in RUNNER_CONFIG), "greenlatch.toml",
)  # fmt: skip


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Limits:
    attempts: int = 3
    minutes: float = 60.0
    silence: float = 10.0
    check_minutes: float = 15.0
    usd: float | None = None


@dataclass(frozen=True)
class Task:
    id: str
    goal: str
    check: str | None = None
    thaw: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    checks: dict[str, str] = field(default_factory=dict)
    limits: Limits = Limits()
    build: tuple[str, ...] = ("claude",)
    review: str | None = None
    rules: Rules = Rules()
    hosts: dict[str, list[str]] = field(default_factory=dict)
    tasks: tuple[Task, ...] = ()


# ---------------------------------------------------------------- config

def _table(data: dict, key: str, allowed: set[str]) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table")
    for name in value:
        if name not in allowed:
            raise ConfigError(f"unknown key [{key}].{name}")
    return value


def _strings(value, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(s, str) and s for s in value):
        raise ConfigError(f"{where} must be a list of non-empty strings")
    return tuple(value)


def _num(value, where: str, integer: bool = False) -> float:
    ok = isinstance(value, int) if integer else isinstance(value, (int, float))
    if not ok or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{where} must be a positive {'integer' if integer else 'number'}")
    return value


def _command(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where} must be a non-empty string")
    return value


def load(root: Path) -> Config:
    path = Path(root) / "greenlatch.toml"
    if not path.exists():
        return Config()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"greenlatch.toml: {error}") from None
    for name in data:
        if name not in {"checks", "limits", "hosts", "policy", "host", "task"}:
            raise ConfigError(f"unknown section [{name}]")

    checks_raw = data.get("checks", {})
    if not isinstance(checks_raw, dict):
        raise ConfigError("[checks] must be a table")
    checks = {k: _command(v, f"[checks].{k}") for k, v in checks_raw.items()}

    raw = _table(data, "limits", {"attempts", "minutes", "silence", "check_minutes", "usd"})
    limits = Limits(**{
        k: int(_num(v, f"[limits].{k}", True)) if k == "attempts"
        else float(_num(v, f"[limits].{k}"))
        for k, v in raw.items()
    })  # fmt: skip # noqa: E501

    raw = _table(data, "hosts", {"build", "review"})
    build = raw.get("build", ["claude"])
    build = (build,) if isinstance(build, str) and build else _strings(build, "[hosts].build")
    if not build:
        raise ConfigError("[hosts].build must not be empty")
    review = raw.get("review")
    if review is not None and (not isinstance(review, str) or not review):
        raise ConfigError("[hosts].review must be a non-empty string")

    raw = _table(data, "policy", {"allow", "deny", "frozen"})
    lists = {k: _strings(v, f"[policy].{k}") for k, v in raw.items()}
    for key in ("allow", "deny"):
        for pattern in lists.get(key, ()):
            try:
                re.compile(pattern)
            except re.error as error:
                raise ConfigError(f"[policy].{key}: bad regex {pattern!r}: {error}") from None
    rules = Rules(**lists)

    hosts_raw = data.get("host", {})
    if not isinstance(hosts_raw, dict):
        raise ConfigError("[host] must be a table")
    hosts = {}
    for name, body in hosts_raw.items():
        if not isinstance(body, dict) or set(body) != {"cmd"}:
            raise ConfigError(f"[host.{name}] must contain exactly: cmd")
        hosts[name] = list(_strings(body["cmd"], f"[host.{name}].cmd"))

    tasks_raw = data.get("task", [])
    if not isinstance(tasks_raw, list):
        raise ConfigError("[[task]] must be an array of tables")
    tasks, seen = [], set()
    for i, body in enumerate(tasks_raw):
        where = f"[[task]] #{i + 1}"
        if not isinstance(body, dict):
            raise ConfigError(f"{where} must be a table")
        for key in body:
            if key not in {"id", "goal", "check", "thaw"}:
                raise ConfigError(f"unknown key {where}.{key}")
        tid = body.get("id")
        if not isinstance(tid, str) or not TASK_ID.fullmatch(tid):
            raise ConfigError(f"{where}.id must match {TASK_ID.pattern}")
        if tid in seen:
            raise ConfigError(f"duplicate task id {tid!r}")
        seen.add(tid)
        goal = body.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ConfigError(f"{where}.goal must be a non-empty string")
        check = body.get("check")
        if check is not None:
            check = _command(check, f"{where}.check")
        tasks.append(Task(tid, goal, check, _strings(body.get("thaw", []), f"{where}.thaw")))
    return Config(checks, limits, build, review, rules, hosts, tuple(tasks))


# ---------------------------------------------------------------- checks

@dataclass(frozen=True)
class CheckResult:
    ok: bool
    name: str
    command: str
    code: int | None
    output: str
    signature: str
    seconds: float


_VOLATILE = [
    (re.compile(r"\x1b\[[0-9;?]*[A-Za-z]"), ""),
    (re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?"), "<ts>"),
    (re.compile(r"(?:[A-Za-z]:)?[\\/][^\s'\"]*?[\\/](?i:tmp|temp)[\\/][^\s'\"]*"), "<tmp>"),
    (re.compile(r"0x[0-9a-fA-F]+"), "<addr>"),
    (re.compile(r"\d+(?:\.\d+)?\s*(?:ms|secs?|seconds|s)\b"), "<t>"),
]


BLOCKED = re.compile(r"GREENLATCH:\s*BLOCKED\b[\s:*_`]*(.*)")
MARKDOWN = "*_`#- \t"
# "BLOCKED is not applicable here" is not giving up; "is not possible without a key" is.
NOT_BLOCKED = re.compile(
    r"(?:(?:(?:is|was)\s+not|(?:is|was)n['\u2019]t|not)\s+(?:applicable|needed|necessary|required|relevant)"
    r"|(?:does\s+not|doesn['\u2019]t)\s+apply)"
    r"(?:\s+here)?\s*(?:$|[.,;:!(\u2013\u2014-]|(?:because|since|as)\b)"
    r"|(?:n/a|none|no)\s*[.!]?\s*$", re.I)  # fmt: skip


def blocked_reason(text: str, lines: int = 5) -> str | None:
    """The reason from a `GREENLATCH: BLOCKED` line among the last `lines` lines of a reply."""
    for line in [line for line in text.splitlines() if line.strip()][-lines:]:
        if match := BLOCKED.match(line.lstrip("> ").strip(MARKDOWN)):
            reason = match.group(1).strip(MARKDOWN)
            if reason != "<reason>" and not NOT_BLOCKED.match(reason):  # quoted back, or denied
                return reason or "no reason given"
    return None


def signature(output: str, root: Path | None = None) -> str:
    if root is not None:
        for form in (str(root), root.as_posix()):
            output = output.replace(form, "<root>")
    for pattern, repl in _VOLATILE:
        output = pattern.sub(repl, output)
    return hashlib.sha256(output.strip().encode("utf-8", "replace")).hexdigest()[:12]


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill proc and everything it started. POSIX relies on start_new_session=True."""
    try:
        if os.name == "nt":
            cmd = ["taskkill", "/T", "/F", "/PID", str(proc.pid)]
            subprocess.run(cmd, capture_output=True, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_one(root: Path, command: str, timeout: float) -> tuple[int | None, str, float]:
    start = time.monotonic()
    # A temp file, not a pipe: a grandchild holding a pipe open would block the read forever.
    with tempfile.TemporaryFile() as sink:
        proc = subprocess.Popen(
            command, shell=True, cwd=root, stdin=subprocess.DEVNULL, stdout=sink,
            stderr=subprocess.STDOUT, env={**os.environ, "CI": "1", "PWD": str(root)},
            start_new_session=os.name != "nt",
        )  # fmt: skip
        code, deadline = None, time.monotonic() + timeout
        try:
            while code is None and not CANCEL.is_set() and time.monotonic() < deadline:
                try:
                    code = proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
        except BaseException:  # Ctrl+C must not orphan the check
            kill_tree(proc)
            raise
        if code is None:
            kill_tree(proc)
            proc.wait()
        sink.seek(0)
        text = sink.read().decode("utf-8", "replace")
    return code, text, time.monotonic() - start


def run_checks(root: Path, checks: dict[str, str], ledger, minutes: float) -> CheckResult:
    """Run checks in order, stopping at the first failure. No checks is an error, never a pass."""
    if not checks:
        raise ConfigError("no checks configured: add a [checks] entry to greenlatch.toml")
    root = Path(root)
    for name, command in checks.items():
        code, full, seconds = _run_one(root, command, minutes * 60)
        if code is None:
            full += "\n[greenlatch: interrupted]" if CANCEL.is_set() else (
                f"\n[greenlatch: killed after {minutes:g} minutes]"
            )
        ok = code == 0
        sig = "" if ok else signature(full, root)
        ledger.append("check", name=name, command=command, ok=ok, code=code,
                      seconds=round(seconds, 2), signature=sig, blob=ledger.put(full))  # fmt: skip
        result = CheckResult(ok, name, command, code, ledger.clip(full), sig, seconds)
        if not ok:
            break
    return result


# ---------------------------------------------------------------- guard

def _files(root: Path):
    """Yield (relative posix path, absolute path) for every file, in one walk."""
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = Path(base).relative_to(root).as_posix()
        for name in names:
            if not name.endswith(".pyc"):
                yield (name if rel == "." else f"{rel}/{name}"), Path(base, name)


def _ignored(root: Path) -> set[str]:
    """What git ignores right now; folders end in a slash. Empty outside a git repository."""
    cmd = ["git", "ls-files", "-oi", "--exclude-standard", "--directory", "-z"]
    try:
        out = subprocess.run(cmd, cwd=root, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return set()
    return {name for name in out.decode("utf-8", "replace").split("\0") if name}


def _is_link(path: Path) -> bool:
    try:
        os.readlink(path)  # also true for Windows junctions, which is_symlink() misses
        return True
    except (OSError, ValueError):
        return False


PACKAGE_RUNNERS = {"npm", "pnpm", "yarn", "bun", "npx"}
BUILD_FILES = {
    "make": ("Makefile", "GNUmakefile", "makefile"), "just": ("justfile", "Justfile", ".justfile"),
    "nox": ("noxfile.py",), "rake": ("Rakefile", "rakefile"),
    "task": ("Taskfile.yml", "Taskfile.yaml"),
}  # fmt: skip


def _check_files(root: Path, checks: Iterable[str]) -> tuple[str, ...]:
    """Files a check command runs or reads: its script arguments and its build file."""
    found = []
    for command in checks:
        for word in command.replace("\\", "/").split():
            word = word.strip("\"'")
            word = word[2:] if word.startswith("./") else word
            if word in BUILD_FILES:
                found += [name for name in BUILD_FILES[word] if (root / name).is_file()]
            try:
                if word and (root / word).is_file() and (root / word).resolve().is_relative_to(
                    root.resolve()
                ):
                    found.append(word)
            except OSError:
                pass
    return tuple(found)


def _uses_package_runner(checks: Iterable[str]) -> bool:
    return any(w in PACKAGE_RUNNERS for c in checks for w in re.split(r"[\s;&|]+", c))


class Guard:
    """Holds frozen files in memory (the agent can write to disk) and puts them back."""

    def __init__(
        self, root: Path, globs: Iterable[str], thaw: Iterable[str] = (), checks: Iterable[str] = ()
    ):
        self.root, self.thaw = Path(root), tuple(thaw)
        checks = list(checks)
        self.explicit = tuple(globs) + _check_files(self.root, checks)
        self.globs = DEFAULT_FROZEN + self.explicit
        self.ignored = _ignored(self.root)  # taken once: the agent can edit .gitignore later
        self.scripts = self._read_scripts() if _uses_package_runner(checks) else None
        self.snapshot: dict[str, tuple[bytes, int]] = {}
        self.links: set[str] = set()
        for rel, path in _files(self.root):
            if not matches(rel, self.globs) or matches(rel, self.thaw) or self._not_ours(rel):
                continue
            if _is_link(path):
                self.links.add(rel)
            else:
                try:
                    self.snapshot[rel] = path.read_bytes(), path.stat().st_mode
                except OSError:
                    pass

    def _not_ours(self, rel: str) -> bool:
        """Ignored since before the task: test output, tox environments. Named files still count."""
        folders = (f"{p}/" for p in PurePosixPath(rel).parents)
        ignored = rel in self.ignored or any(f in self.ignored for f in folders)
        return ignored and not matches(rel, self.explicit)

    def restore(self) -> list[str]:
        touched = []
        for rel, (data, mode) in self.snapshot.items():
            path = self.root / rel
            self._clear_way(path)
            if path.is_file() and path.read_bytes() == data:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
            touched.append(rel)
        for rel, path in _files(self.root):
            known = rel in self.snapshot or rel in self.links or matches(rel, self.thaw)
            if not known and matches(path.name, RUNNER_CONFIG) and not self._not_ours(rel):
                path.unlink(missing_ok=True)
                touched.append(rel)
        if self._restore_scripts():
            touched.append("package.json (scripts)")
        return sorted(touched)

    # package.json: `npm test` runs whatever the "test" script says, so the scripts that existed
    # at the start are put back while dependencies and new scripts stay editable.
    def _read_scripts(self) -> tuple[bytes, dict] | None:
        path = self.root / "package.json"
        if matches("package.json", self.thaw) or not path.is_file():
            return None
        try:
            original = path.read_bytes()
            scripts = json.loads(original).get("scripts", {})
            return original, scripts if isinstance(scripts, dict) else {}
        except (OSError, ValueError, AttributeError):
            return None

    def _restore_scripts(self) -> bool:
        if not self.scripts:
            return False
        original, scripts = self.scripts
        path = self.root / "package.json"
        try:
            data = json.loads(path.read_bytes())
            now = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
            # npm runs a new pre<name>/post<name> around an existing script, so those go too
            hooks = {f"{p}{n}" for n in scripts for p in ("pre", "post")} - scripts.keys()
            if all(now.get(k) == v for k, v in scripts.items()) and not hooks & now.keys():
                return False
            data["scripts"] = {**{k: v for k, v in now.items() if k not in hooks}, **scripts}
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except (OSError, ValueError, AttributeError):
            path.write_bytes(original)  # missing or no longer JSON: back to the original
        return True

    def _clear_way(self, path: Path) -> None:
        """Remove links and wrong file types on the way, so a write cannot land elsewhere."""
        relative = path.relative_to(self.root)
        for step in (*reversed(relative.parents[:-1]), relative):
            here = self.root / step
            if _is_link(here):
                os.rmdir(here) if os.name == "nt" and here.is_dir() else here.unlink()
            elif here != path and here.is_file():
                here.unlink()
            elif here == path and here.is_dir():
                shutil.rmtree(here)
