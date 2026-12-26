"""MCP stdio server: greenlatch's tools (read, edit, run, blob, check, consult).

Newline-delimited JSON-RPC 2.0. Nothing but protocol messages may reach stdout. The
2025-11 revisions open with `initialize`; revision 2026-07-28 is stateless and opens with
`server/discover` (no initialize, no ping). Both are answered, so old and new clients work.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import anchors, gate, hosts, policy
from .ledger import Ledger

OLD_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
VERSIONS = (*OLD_VERSIONS, "2026-07-28")
MODES_READONLY = ("read", "web")
GUARDED = ("edit", "run", "check")  # refused when the host runs in a read-only mode
TYPES = {"string": str, "integer": int, "number": (int, float), "array": list, "object": dict}


def _tool(description: str, required: list[str], **props) -> dict:
    schema = {"type": "object", "properties": props, "required": required}
    return {"description": description, "inputSchema": schema}


def _p(kind: str, text: str = "") -> dict:
    return {"type": kind, **({"description": text} if text else {})}


EDIT = {"type": "object", "properties": {
    "op": {"enum": ["replace", "insert_after", "delete"]}, "at": _p("string"),
    "to": _p("string"), "text": _p("string")}, "required": ["op", "at"]}  # fmt: skip
TOOLS = {
    "read": _tool(
        "Read a file. Every line starts with an anchor like 12:a3f| that edit needs.",
        ["path"], path=_p("string"), start=_p("integer"), limit=_p("integer", "default 400")),
    "edit": _tool(
        "Edit a file by anchor. at/to are anchors copied from read (12:a3f); op replace, "
        "insert_after (at '0' = top) or delete. Stale anchors are rejected with fresh ones; "
        "edits apply together or not at all.",
        ["path", "edits"], path=_p("string"), edits={"type": "array", "items": EDIT}),
    "run": _tool(
        "Run a shell command in the project root. Returns 'exit N' and clipped output.",
        ["command"], command=_p("string"), minutes=_p("number", "default 5, max 30")),
    "blob": _tool(
        "Page through or grep a full output that was cut (cut notes name the blob id).",
        ["id"], id=_p("string"), start=_p("integer"), limit=_p("integer"),
        grep=_p("string", "regex; keep matching lines")),
    "check": _tool(
        "Run the project's checks from greenlatch.toml. Returns pass/fail and output.", []
    ),
    "consult": _tool(
        "Ask another agent CLI a question; it can only read.", ["question"],
        question=_p("string"), host=_p("string", "default: [hosts].review")),
}  # fmt: skip


class ToolError(Exception):
    pass


class Denied(ToolError):
    pass


def _validate(name: str, args) -> None:
    schema = TOOLS[name]["inputSchema"]
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    for key in schema["required"]:
        if key not in args:
            raise ToolError(f"missing required argument '{key}'")
    for key, value in args.items():
        kind = schema["properties"].get(key, {}).get("type")
        bad = isinstance(value, bool) and kind != "boolean"
        if kind and (bad or not isinstance(value, TYPES[kind])):
            raise ToolError(f"argument '{key}' must be of type {kind}")


class Server:
    def __init__(self, root: Path, stdout):
        self.root, self.out = Path(root).resolve(), stdout
        self.ledger = Ledger(self.root)
        self.children: set[subprocess.Popen] = set()
        self.write_lock = threading.Lock()
        self.slots = threading.Semaphore(8)

    # ------------------------------------------------------------ transport
    def send(self, message: dict) -> None:
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.write_lock:
            try:
                self.out.write(data)
                self.out.flush()
            except (OSError, ValueError):
                pass  # the client is gone; the read loop will notice

    def reply(self, id, result=None, error=None) -> None:
        body = {"error": error} if error else {"result": {"resultType": "complete", **result}}
        self.send({"jsonrpc": "2.0", "id": id, **body})

    def handle(self, message) -> None:
        if not isinstance(message, dict) or "method" not in message:
            return self.reply(None, error={"code": -32600, "message": "invalid request"})
        method, id, params = message["method"], message.get("id"), message.get("params")
        if "id" not in message:
            return  # notifications get no reply
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return self.reply(id, error={"code": -32602, "message": "params must be an object"})
        if method == "tools/call":
            threading.Thread(target=self.call_async, args=(id, params), daemon=True).start()
        elif method == "initialize":
            wanted = params.get("protocolVersion")
            version = wanted if wanted in OLD_VERSIONS else OLD_VERSIONS[-1]
            self.reply(id, {"protocolVersion": version, **self.identity()})
        elif method == "server/discover":
            self.reply(id, {"supportedVersions": list(VERSIONS), **self.identity()})
        elif method == "ping":
            self.reply(id, {})
        elif method == "tools/list":
            tools = [{"name": name, **spec} for name, spec in TOOLS.items()]
            self.reply(id, {"tools": tools, "ttlMs": 60000, "cacheScope": "public"})
        else:
            self.reply(id, error={"code": -32601, "message": f"method not found: {method}"})

    @staticmethod
    def identity() -> dict:
        info = {"name": "greenlatch", "version": "0.1"}
        return {"capabilities": {"tools": {}}, "serverInfo": info,
                "_meta": {"io.modelcontextprotocol/serverInfo": info}}  # fmt: skip

    def call_async(self, id, params) -> None:
        with self.slots:
            try:
                name = params.get("name")
                if not isinstance(name, str) or name not in TOOLS:
                    message = f"unknown tool: {name}"
                    return self.reply(id, error={"code": -32602, "message": message})
                text, ok = self.call(name, params.get("arguments") or {})
                self.reply(id, {"content": [{"type": "text", "text": text}], "isError": not ok})
            except Exception as error:  # every request gets exactly one reply
                self.reply(id, error={"code": -32603, "message": f"internal error: {error}"})

    # ------------------------------------------------------------ tools
    def call(self, name: str, args) -> tuple[str, bool]:
        started = time.monotonic()
        try:
            _validate(name, args)
            if name in GUARDED and os.environ.get("GREENLATCH_MODE") in MODES_READONLY:
                raise Denied(f"{name} is off: this session is read-only. Report what you found.")
            text, ok = getattr(self, f"tool_{name}")(**args), True
        except Denied as error:
            self.log("denied", tool=name, reason=str(error))
            text, ok = f"denied: {error}", False
        except (ToolError, anchors.StaleAnchor, anchors.BadEdit, gate.ConfigError, OSError,
                KeyError, TypeError) as error:
            text, ok = str(error.args[0] if isinstance(error, KeyError) else error), False
        except Exception as error:  # a bug must not kill the server
            text, ok = f"internal error: {type(error).__name__}: {error}", False
        self.log("tool", name=name, ok=ok, seconds=round(time.monotonic() - started, 2))
        return text, ok

    def log(self, type: str, **data) -> None:
        try:
            self.ledger.append(type, **data)
        except Exception:
            pass  # the answer matters more than the log line

    def path(self, value: str, kind: str) -> Path:
        path = (self.root / value).resolve()
        if reason := policy.decide(kind, str(path), self.root, gate.load(self.root).rules):
            raise Denied(reason)
        return path

    def tool_read(self, path, start=1, limit=400):
        raw = self.path(path, "read").read_bytes()
        text = raw.decode("utf-8", "replace").removeprefix("\ufeff")  # split like anchors does
        total = len(anchors._split(text))
        out = anchors.render(text, start, limit)
        more = f"\n[{total} lines in all; continue with start={start + limit}]"
        return out + (more if start + limit <= total else "")

    def tool_edit(self, path, edits):
        return anchors.edit_file(self.path(path, "write"), edits)

    def tool_run(self, command, minutes=5):
        if not 0 < minutes <= 30:
            raise ToolError("minutes must be between 0 and 30")
        reason = policy.decide("shell", command, self.root, gate.load(self.root).rules)
        if not reason and os.environ.get("GREENLATCH_MODE") == "edit":
            reason = policy.loop_owned(command)
        if reason:
            raise Denied(reason)
        with tempfile.TemporaryFile() as sink:  # a pipe could be held open by a grandchild
            proc = subprocess.Popen(
                command, shell=True, cwd=self.root, stdin=subprocess.DEVNULL, stdout=sink,
                stderr=subprocess.STDOUT, start_new_session=os.name != "nt")  # fmt: skip
            self.children.add(proc)
            try:
                code = proc.wait(timeout=minutes * 60)
            except subprocess.TimeoutExpired:
                gate.kill_tree(proc)
                proc.wait()
                code = f"timeout (killed after {minutes:g} min)"
            finally:
                self.children.discard(proc)
            sink.seek(0)
            output = sink.read().decode("utf-8", "replace")
        return f"exit {code}\n{self.ledger.clip(output)}"

    def tool_blob(self, id, start=1, limit=200, grep=None):
        lines = self.ledger.get(id).splitlines()
        if grep is not None:
            try:
                pattern = re.compile(grep)
            except re.error as error:
                raise ToolError(f"bad regex: {error}") from None
            lines = [line for line in lines if pattern.search(line)]
        return self.ledger.clip("\n".join(lines[max(start, 1) - 1 :][:limit]))

    def tool_check(self):
        config = gate.load(self.root)
        result = gate.run_checks(self.root, config.checks, self.ledger, config.limits.check_minutes)
        return f"{'pass' if result.ok else 'fail'}: {result.name}\n{result.output}"

    def tool_consult(self, question, host=None):
        config = gate.load(self.root)
        spec = host or config.review
        if not spec:
            raise ToolError("no host to ask: pass host, or set review under [hosts] "
                            "in greenlatch.toml")  # fmt: skip
        result = hosts.get(spec, config).run(question, self.root, mode="read")
        if result.error:
            raise ToolError(result.error)
        return self.ledger.clip(result.text)

    def close(self) -> None:
        for proc in list(self.children):
            gate.kill_tree(proc)


def serve(root: Path, stdin=None, stdout=None) -> None:
    server = Server(root, stdout or sys.stdout.buffer)
    stdin = stdin or sys.stdin.buffer
    try:
        for line in iter(stdin.readline, b""):
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except ValueError:
                server.reply(None, error={"code": -32700, "message": "parse error"})
                continue
            try:
                server.handle(message)
            except Exception as error:  # a bad request must not stop the server
                if isinstance(message, dict) and "id" in message:
                    server.reply(message["id"], error={"code": -32603, "message": str(error)})
    finally:
        hosts.CANCEL.set()
        server.close()
        # Kept for good: Python aborts if a worker is still writing to stdout while it shuts down.
        server.write_lock.acquire(timeout=5)
