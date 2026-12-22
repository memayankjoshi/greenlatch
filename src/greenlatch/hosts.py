"""One adapter per agent CLI: build the command line, run it under limits, parse the result.

Prompts always travel on stdin. On Windows many CLIs are .cmd shims, and cmd.exe would interpret
characters such as % and & in an argument.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import quota
from .gate import CANCEL, Config, ConfigError, kill_tree

# edit: change files and run commands. read: look only. web: read plus web search and fetch.
MODES = ("edit", "read", "web")
MAX_DEPTH = 2


@dataclass(frozen=True)
class Usage:
    """`input` counts every prompt token, `cached` is the part of it served from cache."""

    input: int = 0
    cached: int = 0
    output: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            self.input + other.input, self.cached + other.cached, self.output + other.output
        )


@dataclass
class Result:
    text: str = ""
    session: str | None = None
    usage: Usage = field(default_factory=Usage)
    usd: float | None = None  # None means the host did not say
    error: str | None = None
    seconds: float = 0.0
    quota: dict | None = None  # see quota.py; None means the host did not say


def record(ledger, host: Host, mode: str, prompt: str, result: Result, **where) -> None:
    """Log one host run. Prompt and answer go to blobs, so any run can be read back later."""
    ledger.append(
        "host_run",
        host=str(host),
        mode=mode,
        **where,
        session=result.session,
        seconds=result.seconds,
        usage=asdict(result.usage),
        usd=result.usd,
        error=result.error,
        prompt=ledger.put(prompt),
        answer=ledger.put(result.text),
    )


def greenlatch_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "greenlatch", *args]


def _json_lines(text: str) -> Iterable[dict]:
    for line in text.splitlines():
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


class Host:
    name = ""
    program = ""

    def __init__(self, model: str | None = None, effort: str | None = None):
        self.model, self.effort = model, effort

    def __str__(self) -> str:
        model = f":{self.model}" if self.model else ""
        return self.name + model + (f"#{self.effort}" if self.effort else "")

    def command(self, mode: str, session: str | None, usd: float | None, cwd: Path) -> list[str]:
        raise NotImplementedError

    def stdin(self, prompt: str) -> str:
        return prompt

    def env(self, mode: str) -> dict[str, str]:
        return {}

    def parse(self, stdout: str) -> Result:
        raise NotImplementedError

    def used_up_until(self) -> float | None:
        """When the host can work again, or None when it can now or nothing is known."""
        return None

    def available(self) -> bool:
        return shutil.which(self.program) is not None

    def run(
        self,
        prompt: str,
        cwd: Path,
        mode: str = "edit",
        session: str | None = None,
        seconds: float = 3600,
        silence: float = 600,
        usd: float | None = None,
    ) -> Result:
        assert mode in MODES
        depth = int(os.environ.get("GREENLATCH_DEPTH", "0"))
        if depth >= MAX_DEPTH:
            return Result(error=f"refused: agents are already nested {depth} deep")
        program = shutil.which(self.program)
        if program is None:
            return Result(error=f"{self.program} is not installed or not on PATH")
        if until := self.used_up_until():
            return Result(error=f"quota used up until {quota.when(until)}", usd=0.0)
        argv = [program, *self.command(mode, session, usd, cwd)]
        env = {
            **os.environ,
            "PWD": str(Path(cwd).resolve()),  # OpenCode trusts PWD over its real working folder
            **self.env(mode),
            "GREENLATCH_DEPTH": str(depth + 1),
            "GREENLATCH_MODE": mode,
        }
        started = time.monotonic()
        code, stdout, stderr, stopped = _execute(
            argv, self.stdin(prompt), cwd, env, seconds, silence
        )
        result = self.parse(stdout)
        if result.quota:
            quota.save(self.name, result.quota)
        result.seconds = round(time.monotonic() - started, 1)
        if stopped:
            result.error = stopped
        elif code != 0 and not result.error:
            detail = (stderr.strip() or stdout.strip())[-600:]
            result.error = f"{self.program} exited with {code}: {detail}"
        elif not result.error and not result.text.strip():
            result.error = f"{self.program} returned no answer. {stderr.strip()[-400:]}".strip()
        return result


def _execute(
    argv: list[str], prompt: str, cwd: Path, env: dict, seconds: float, silence: float
) -> tuple[int | None, str, str, str | None]:
    """Run to completion, or stop the process tree on timeout or silence."""
    chunks: dict[str, list[bytes]] = {"out": [], "err": []}
    last = [time.monotonic()]

    def pump(stream, key):
        while data := stream.read1(65536):
            chunks[key].append(data)
            last[0] = time.monotonic()

    # A file, not a pipe: a host that never reads its input cannot block us.
    with tempfile.TemporaryFile() as source:
        source.write(prompt.encode())
        source.seek(0)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=os.name != "nt",
            )
        except OSError as error:
            return None, "", "", f"could not start {argv[0]}: {error}"
    threads = [
        threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True),
    ]
    for thread in threads:
        thread.start()
    deadline, stopped = time.monotonic() + seconds, None
    try:
        while proc.poll() is None:
            now = time.monotonic()
            if CANCEL.is_set():
                stopped = "stopped: interrupted"
            elif now > deadline:
                stopped = f"stopped: time limit of {seconds / 60:.1f} min reached"
            elif now - last[0] > silence:
                stopped = f"stopped: no output for {silence / 60:.1f} min"
            if stopped:
                break
            time.sleep(0.1)
    finally:
        # Also reached on Ctrl+C: never leave an agent running unattended.
        if proc.poll() is None or os.name != "nt":  # POSIX: also the leftovers of a clean exit
            kill_tree(proc)
    for thread in threads:
        # A server the agent left running can hold the pipe open, so do not wait for it.
        thread.join(timeout=3)
    out, err = (b"".join(list(chunks[key])).decode("utf-8", "replace") for key in ("out", "err"))
    return proc.returncode, out, err, stopped


class Claude(Host):
    name = program = "claude"
    _read = "Read,Grep,Glob"

    def __init__(self, model=None, effort=None):
        super().__init__(model, effort)
        self._billed: dict[str, float] = {}

    def command(self, mode, session, usd, cwd):
        argv = ["-p", "--output-format", "stream-json", "--verbose"]
        # Nobody is there to approve calls, so the policy hook comes along on every run.
        argv += ["--settings", str(self._settings())]
        if mode == "edit":
            argv += ["--permission-mode", "acceptEdits"]
            argv += ["--allowedTools", "Bash,PowerShell,Read,Edit,Write,Grep,Glob"]
        else:
            # Reviewers and researchers start clean: no personal hooks, plugins or MCP servers.
            tools = self._read + (",WebSearch,WebFetch" if mode == "web" else "")
            argv += ["--setting-sources", "", "--strict-mcp-config"]
            argv += ["--permission-mode", "dontAsk", "--tools", tools, "--allowedTools", tools]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            argv += ["--effort", self.effort]
        if usd is not None:
            argv += ["--max-budget-usd", f"{usd:.2f}"]
        if session:
            argv += ["--resume", session]
        return argv

    @staticmethod
    def _settings() -> Path:
        hook = {"type": "command", "command": sys.executable}
        hook["args"] = greenlatch_command("hook", "claude")[1:]
        text = json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [hook]}]}})
        # In the home folder, so a run never writes into the project. Named by content.
        name = hashlib.sha256(text.encode()).hexdigest()[:12]
        path = Path.home() / ".greenlatch" / f"claude-{name}.json"
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return path

    def used_up_until(self):
        return quota.used_up_until(self.name)

    def parse(self, stdout):
        final, limits = {}, None
        for event in _json_lines(stdout):
            if event.get("type") == "result":
                final = event
            elif event.get("type") == "rate_limit_event":
                limits = quota.from_claude(event.get("rate_limit_info")) or limits
        if not final:
            return Result(error="claude ended without a result", quota=limits)
        raw = final.get("usage") or {}
        cached = raw.get("cache_read_input_tokens", 0)
        written = raw.get("cache_creation_input_tokens", 0)
        session, total = final.get("session_id"), final.get("total_cost_usd")
        usd = None
        if total is not None:
            # A resumed session reports what the whole conversation has cost so far.
            usd = max(0.0, total - self._billed.get(session, 0.0))
            self._billed[session] = total
        text = final.get("result") or ""
        failed = final.get("is_error") or final.get("subtype") != "success"
        return Result(
            text=text,
            session=session,
            usage=Usage(
                raw.get("input_tokens", 0) + cached + written, cached, raw.get("output_tokens", 0)
            ),
            usd=usd,
            error=(text or final.get("subtype") or "failed") if failed else None,
            quota=limits,
        )


class Codex(Host):
    name = program = "codex"

    def command(self, mode, session, usd, cwd):
        argv = ["exec", "--json", "--skip-git-repo-check", "-C", str(cwd)]
        argv += ["--sandbox", "workspace-write" if mode == "edit" else "read-only"]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            argv += ["-c", f"model_reasoning_effort={self.effort}"]
        if mode == "web":
            argv += ["-c", "web_search=live"]
        return argv + (["resume", session, "-"] if session else ["-"])

    def parse(self, stdout):
        result = Result()
        for event in _json_lines(stdout):
            kind = event.get("type")
            if kind == "thread.started":
                result.session = event.get("thread_id")
            elif kind == "item.completed" and event["item"].get("type") == "agent_message":
                result.text = event["item"].get("text", "")
            elif kind == "turn.completed":
                raw = event.get("usage") or {}
                result.usage += Usage(
                    raw.get("input_tokens", 0),
                    raw.get("cached_input_tokens", 0),
                    raw.get("output_tokens", 0),
                )
                result.error = None
            elif kind == "turn.failed":
                result.error = (event.get("error") or {}).get("message", "turn failed")
        return result


class Antigravity(Host):
    name = program = "agy"

    def command(self, mode, session, usd, cwd):
        argv = ["--input-format", "stream-json", "--output-format", "stream-json"]
        # Shell approval in edit mode comes from greenlatch's PreToolUse hook (see hook.py).
        argv += ["--mode", "accept-edits" if mode == "edit" else "plan"]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            argv += ["--effort", self.effort]
        if session:
            argv += ["--conversation", session]
        return argv

    def stdin(self, prompt):
        return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"

    def parse(self, stdout):
        final = {}
        for event in _json_lines(stdout):
            if event.get("event") == "result":
                final = event.get("result") or {}
        if not final:
            return Result(error="agy ended without a result")
        raw = final.get("usage") or {}
        status = final.get("status")
        return Result(
            text=final.get("response") or "",
            session=final.get("conversation_id"),
            usage=Usage(
                raw.get("input_tokens", 0),
                raw.get("cache_read_tokens", 0),
                raw.get("output_tokens", 0),
            ),
            error=None if status == "SUCCESS" else final.get("error") or f"status {status}",
        )


class OpenCode(Host):
    name = program = "opencode"

    def __init__(self, model=None, effort=None):
        super().__init__(model, effort)
        if effort and not model:
            raise ConfigError("opencode needs a model before #effort: opencode:provider/model#high")

    def command(self, mode, session, usd, cwd):
        # --standalone: the shared background server would not see our environment.
        argv = ["run", "--standalone", "--format", "json"]
        argv += ["--auto"] if mode == "edit" else ["--agent", f"greenlatch-{mode}"]
        if self.model:
            argv += ["--model", self.model + (f"#{self.effort}" if self.effort else "")]
        if session:
            argv += ["--session", session]
        return argv

    def env(self, mode):
        from .install import opencode_plugin_dir

        # Outside the project, like Claude's settings. The folder must be a native path.
        plugin = opencode_plugin_dir(Path.home() / ".greenlatch" / "opencode-plugin")
        config = {"plugins": [str(plugin)]}
        if mode == "edit":
            return {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}
        allowed = ["read", "glob", "grep"]
        allowed += ["webfetch", "websearch"] if mode == "web" else []
        rules = [{"action": "*", "resource": "*", "effect": "deny"}]
        rules += [{"action": name, "resource": "*", "effect": "allow"} for name in allowed]
        agent = {"description": "Read-only", "mode": "primary", "permissions": rules}
        config["agents"] = {f"greenlatch-{mode}": agent}
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}

    def parse(self, stdout):
        result, cost = Result(), None
        for event in _json_lines(stdout):
            kind, part = event.get("type"), event.get("part") or {}
            result.session = event.get("sessionID") or result.session
            if kind == "text":
                result.text = part.get("text", "")
            elif kind == "step_finish":
                raw = part.get("tokens") or {}
                cache = raw.get("cache") or {}
                read, write = cache.get("read", 0), cache.get("write", 0)
                result.usage += Usage(
                    raw.get("input", 0) + read + write,
                    read,
                    raw.get("output", 0) + raw.get("reasoning", 0),
                )
                if part.get("cost") is not None:
                    cost = (cost or 0.0) + part["cost"]
            elif kind == "error":
                error = event.get("error") or {}
                result.error = error.get("message") or json.dumps(error)
        result.usd = cost
        return result


class Custom(Host):
    """Any other CLI, from `[host.<name>] cmd = [...]`. Its stdout is the answer."""

    def __init__(self, name: str, cmd: list[str], model=None, effort=None):
        super().__init__(model, effort)
        self.name, self.program, self._args = name, cmd[0], cmd[1:]
        self._prompt = ""

    def stdin(self, prompt):
        return "" if any("{prompt}" in arg for arg in self._args) else prompt

    def run(self, prompt, cwd, *args, **kwargs):
        self._prompt = prompt
        return super().run(prompt, cwd, *args, **kwargs)

    def command(self, mode, session, usd, cwd):
        values = {"{prompt}": self._prompt, "{model}": self.model or "", "{mode}": mode}
        argv = []
        for arg in self._args:
            for key, value in values.items():
                if key in arg:
                    arg = arg.replace(key, value)
                    break
            argv.append(arg)
        return argv

    def parse(self, stdout):
        return Result(text=stdout)


BUILTIN = {host.name: host for host in (Claude, Codex, Antigravity, OpenCode)}


def get(spec: str, config: Config) -> Host:
    """Parse "host", "host:model", "host:model#effort" or "host#effort"."""
    rest, _, effort = spec.partition("#")
    name, _, model = rest.partition(":")
    if name in config.hosts:
        return Custom(name, config.hosts[name], model or None, effort or None)
    if name in BUILTIN:
        return BUILTIN[name](model or None, effort or None)
    known = ", ".join([*BUILTIN, *config.hosts])
    raise ConfigError(f"unknown host {name!r}. Known: {known}. Add others under [host.{name}].")
