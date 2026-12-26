# ruff: noqa: E501
"""`greenlatch hook <host>`: the policy gate hosts call before a tool runs, and the check gate at Stop.

Any failure before a tool runs is a denial (fail closed); any failure at Stop lets the user stop.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

HOSTS = ("claude", "codex", "agy", "opencode")
SHELL = {"bash", "powershell", "run_command", "shell"}
READ = {"read", "read_file", "grep", "glob", "view_file", "list_dir", "find_by_name", "grep_search"}
WRITE = {"edit", "write", "notebookedit", "write_file", "edit_file", "multiedit"}
PATCH = {"apply_patch", "patch"}
PATH_KEYS = (
    "file_path",
    "path",
    "filePath",
    "Path",
    "notebook_path",
    "AbsolutePath",
    "TargetFile",
    "DirectoryPath",
    "SearchDirectory",
    "SearchPath",
)
PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.M)
MAX_BLOCKS = 3


def _items(name: str, args: dict) -> list[tuple[str, str]]:
    """The (kind, value) pairs a tool call amounts to."""
    low = name.lower()
    if low.startswith("mcp__greenlatch__") or low.startswith("greenlatch_"):
        return []  # greenlatch's own MCP server applies the policy itself
    command = next((args[k] for k in ("command", "CommandLine", "cmd") if k in args), None)
    if isinstance(command, list) and all(isinstance(w, str) for w in command):
        command = shlex.join(command)
    if low in PATCH | SHELL and command is not None and not isinstance(command, str):
        raise ValueError(f"{name}: the command is not a string, so it cannot be checked")
    if low in PATCH:
        text = args.get("patchText") or args.get("input") or command or ""
        if not isinstance(text, str):
            raise ValueError(f"{name}: the patch is not a string")
        return [("write", p) for p in PATCH_PATH.findall(text)]
    if low in SHELL:
        return [("shell", command)] if command else []
    path = next((args[k] for k in PATH_KEYS if isinstance(args.get(k), str)), None)
    kind = "read" if low in READ else "write"
    items = [(kind, path)] if path else []
    if isinstance(command, str) and low not in READ | WRITE:  # a tool greenlatch does not know by name
        items.append(("shell", command))
    return items


def _parse(host: str, data: dict) -> tuple[str, str, str, dict, str]:
    """-> (event, tool, session, args, cwd)"""
    if host == "agy":
        call = data.get("toolCall") or {}
        return (data.get("hookEventName", ""), call.get("name", ""),
                data.get("conversationId", ""), call.get("args") or {}, data.get("cwd", ""))  # fmt: skip
    if host == "opencode":  # payload written by assets/opencode-plugin.js
        return (data.get("event", ""), data.get("tool", ""), data.get("session", ""),
                data.get("input") or {}, data.get("cwd", ""))  # fmt: skip
    return (data.get("hook_event_name", ""), data.get("tool_name", ""), data.get("session_id", ""),
            data.get("tool_input") or {}, data.get("cwd", ""))  # fmt: skip


def project_root(cwd: str) -> Path:
    start = Path(cwd or os.getcwd()).resolve()
    for p in (start, *start.parents):
        if (p / "greenlatch.toml").exists() or (p / ".git").exists():
            return p
    return start


def _emit(host: str, stdout, kind: str, reason: str = "") -> None:
    """kind: deny | allow | approve | block | pass"""
    if kind == "deny" and host in ("claude", "codex"):
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}  # fmt: skip
    elif kind == "block" and host in ("claude", "codex"):
        out = {"decision": "block", "reason": reason}
    elif kind in ("deny", "block"):
        out = {"decision": "deny" if kind == "deny" else "continue", "reason": reason}
    elif kind == "approve":
        out = {"decision": "auto_approve"}
    elif kind == "pass" or host in ("agy", "opencode"):
        out = {}
    else:
        return
    stdout.write(json.dumps(out) + "\n")


def _git(root: Path, *args: str) -> bytes | None:
    import subprocess

    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _tree_state(root: Path) -> tuple[bool, str, str]:
    """(has changes vs HEAD, hash of HEAD + diff + untracked contents, HEAD). No git: (True, "", "")."""
    import hashlib

    status = _git(root, "status", "--porcelain", "--untracked-files=all")
    if status is None:
        return True, "", ""
    head = (_git(root, "rev-parse", "HEAD") or b"").strip()
    h = hashlib.sha256(head)
    h.update(_git(root, "diff", "HEAD") or b"")
    for name in sorted(
        (_git(root, "ls-files", "-o", "--exclude-standard", "-z") or b"").split(b"\0")
    ):
        if name:
            h.update(name)
            try:
                h.update((root / name.decode("utf-8", "replace")).read_bytes())
            except OSError:
                pass
    return bool(status.strip()), h.hexdigest(), head.decode()


def _ledger(root: Path):
    """A ledger for a hook: waits at most 5 s for the lock, and a failed note is dropped."""
    from .ledger import Ledger

    class HookLedger(Ledger):
        def append(self, type: str, **data) -> dict:
            try:
                return super().append(type, **data)
            except Exception:  # noqa: BLE001  the decision matters more than its record
                return {}

    return HookLedger(root, wait=5)


def _state_path(root: Path) -> Path:
    return root / ".greenlatch" / "stop-state.json"


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(exist_ok=True)
    if not (path.parent / ".gitignore").exists():
        (path.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    path.write_text(json.dumps(state), encoding="utf-8")


def _stop(host: str, root: Path, session: str, said: str, stdout, stderr) -> None:
    from . import gate
    config = gate.load(root)
    if not config.checks or gate.blocked_reason(said, 15):  # the agent hands back to the user
        return _emit(host, stdout, "pass")
    changed, tree, head = _tree_state(root)
    path = _state_path(root)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if tree and state.get("passed") == tree:
        return _emit(host, stdout, "pass")
    if not changed:  # clean: only held to the checks if HEAD moved since the last good point
        if "head" not in state:
            _save(path, {**state, "head": head})
            return _emit(host, stdout, "pass")
        if state["head"] == head:
            return _emit(host, stdout, "pass")
    ledger = _ledger(root)
    result = gate.run_checks(root, config.checks, ledger, config.limits.check_minutes)
    blocks = state.get("blocks", {}).get(session or "-", 0) + 1 if not result.ok else 0
    gave_up = not result.ok and blocks >= MAX_BLOCKS
    _save(path, {
        "passed": tree if result.ok else state.get("passed"),
        "head": head if result.ok or gave_up else state.get("head", ""),
        # Start over after giving up, so the next request is held to the checks again.
        "blocks": {session or "-": blocks % MAX_BLOCKS},
    })  # fmt: skip
    ledger.append("stop_check", host=host, check=result.name, ok=result.ok, blocks=blocks)
    if result.ok:
        return _emit(host, stdout, "pass")
    if gave_up:
        stderr.write(
            f"greenlatch: check '{result.name}' still fails after {blocks} blocks; letting you stop.\n"
        )
        return _emit(host, stdout, "pass")
    _emit(host, stdout, "block", f"greenlatch check '{result.name}' failed (exit {result.code}). "
          "Fix the code, not the check. If you need the user first, end with "
          f"`GREENLATCH: BLOCKED <reason>`.\n{result.output}")  # fmt: skip


def _gate(host: str, data: dict, stdout) -> None:
    from . import gate
    from .policy import Rules, decide, loop_owned

    event, tool, session, args, cwd = _parse(host, data)
    root = project_root(cwd)
    mode = os.environ.get("GREENLATCH_MODE")
    config = gate.load(root)
    if config.checks and not mode and not _state_path(root).exists():
        _save(
            _state_path(root), {"head": (_git(root, "rev-parse", "HEAD") or b"").strip().decode()}
        )  # baseline for the Stop check
    rules = config.rules
    if mode == "edit":  # the loop's guard restores frozen files itself
        rules = Rules(allow=rules.allow, deny=rules.deny)
    for kind, value in _items(tool, args):
        if kind != "read" and mode in ("read", "web"):
            reason = (
                f"This run is read-only: you cannot run commands or change files ({value[:80]})."
            )
        elif kind == "shell" and mode == "edit" and loop_owned(value, root):
            reason = loop_owned(value, root)
        else:
            if kind != "shell" and not os.path.isabs(value):
                value = os.path.join(cwd or str(root), value)
            reason = decide(kind, value, root, rules)
        if reason:
            try:
                _ledger(root).append(
                    "denied", host=host, tool=tool, kind=kind, value=value[:300], reason=reason
                )
            except Exception:  # noqa: BLE001  the denial matters more than its record
                pass
            return _emit(host, stdout, "deny", reason)
    _emit(host, stdout, "approve" if mode == "edit" and host == "agy" else "allow")


def main(host: str, stdin, stdout, stderr) -> int:
    event = ""
    try:
        data = json.loads(stdin.read())
        if not isinstance(data, dict):
            raise ValueError("payload is not a JSON object")
        event, _, session, _, cwd = _parse(host, data)
    except Exception as error:  # noqa: BLE001
        _emit(host, stdout, "deny", f"greenlatch hook could not read the {host} payload: {error}")
        return 0
    if event in ("Stop", "idle"):
        if os.environ.get("GREENLATCH_MODE"):
            _emit(host, stdout, "pass")
            return 0
        try:
            _stop(
                host,
                project_root(cwd),
                session,
                str(data.get("last_assistant_message") or ""),
                stdout,
                stderr,
            )
        except Exception as error:  # noqa: BLE001  never trap the user at Stop
            stderr.write(f"greenlatch: stop check skipped: {error}\n")
            _emit(host, stdout, "pass")
        return 0
    try:
        _gate(host, data, stdout)
    except Exception as error:  # noqa: BLE001
        _emit(host, stdout, "deny", f"greenlatch hook failed, so the call is blocked: {error}")
    return 0
