import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")
BOOT = "from greenlatch.mcp import serve; from pathlib import Path; serve(Path('.'))"


def q(command: str) -> str:
    return json.dumps(command)  # a TOML basic string


class Client:
    def __init__(self, root: Path, **env):
        full = {**os.environ, "PYTHONPATH": SRC, **env}
        full.pop("GREENLATCH_DEPTH", None)
        self.proc = subprocess.Popen(
            [sys.executable, "-c", BOOT], cwd=root, env=full,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # fmt: skip
        self.lines: queue.Queue = queue.Queue()
        self.raw = b""
        self.next = 1
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self.raw += line
            self.lines.put(json.loads(line))

    def send(self, method, params=None, id=...):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if id is ...:
            id, self.next = self.next, self.next + 1
        if id is not None:
            message["id"] = id
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()
        return id

    def recv(self, timeout=20):
        return self.lines.get(timeout=timeout)

    def ask(self, method, params=None, timeout=20):
        id = self.send(method, params)
        message = self.recv(timeout)
        assert message["id"] == id
        return message

    def call(self, name, **args):
        message = self.ask("tools/call", {"name": name, "arguments": args})
        result = message["result"]
        return result["content"][0]["text"], result["isError"]

    def close(self):
        self.proc.stdin.close()
        code = self.proc.wait(timeout=15)
        self.proc.stdout.close()
        self.proc.stderr.close()
        return code


@pytest.fixture
def project(tmp_path):
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    client = Client(tmp_path)
    client.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    client.send("notifications/initialized", id=None)
    yield client, tmp_path
    if client.proc.poll() is None:
        client.close()


def test_handshake_and_versions(tmp_path):
    client = Client(tmp_path)
    reply = client.ask("initialize", {"protocolVersion": "2025-03-26"})
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert reply["result"]["capabilities"] == {"tools": {}}
    assert client.ask("initialize", {"protocolVersion": "1999-01-01"})["result"][
        "protocolVersion"
    ] == "2025-11-25"
    discovered = client.ask("server/discover")["result"]
    assert "2026-07-28" in discovered["supportedVersions"]
    assert discovered["resultType"] == "complete"
    assert client.close() == 0
    assert b"\r" not in client.raw


def test_list_fits_budget(project):
    client, _ = project
    result = client.ask("tools/list")["result"]
    names = [tool["name"] for tool in result["tools"]]
    assert names == ["read", "edit", "run", "blob", "check", "consult"]
    assert len(json.dumps(result["tools"], separators=(",", ":"))) < 3500


def test_protocol_errors(project):
    client, _ = project
    assert client.ask("nope")["error"]["code"] == -32601
    assert client.ask("ping")["result"] == {"resultType": "complete"}
    client.proc.stdin.write(b"{broken\n")
    client.proc.stdin.flush()
    assert client.recv()["error"]["code"] == -32700
    assert client.ask("tools/call", {"name": "zzz", "arguments": {}})["error"]["code"] == -32602


def test_read_and_edit_and_stale(project):
    client, root = project
    text, bad = client.call("read", path="a.txt", start=2, limit=1)
    assert not bad and text.startswith("2:") and "|two" in text
    anchor = text.split("|")[0]
    edit = {"op": "replace", "at": anchor, "text": "2"}
    text, bad = client.call("edit", path="a.txt", edits=[edit])
    assert not bad and "|2" in text
    assert (root / "a.txt").read_text() == "one\n2\nthree\n"
    text, bad = client.call("edit", path="a.txt", edits=[{"op": "delete", "at": anchor}])
    assert bad and "stale" in text
    assert (root / "a.txt").read_text() == "one\n2\nthree\n"


def test_read_pages(project):
    client, root = project
    (root / "big.txt").write_text("".join(f"row {n}\n" for n in range(1000)), encoding="utf-8")
    text, _ = client.call("read", path="big.txt")
    assert "|row 399" in text and "|row 400" not in text and "start=401" in text


def test_bad_params(project):
    client, _ = project
    assert "missing required argument 'path'" in client.call("read")[0]
    text, bad = client.call("read", path=5)
    assert bad and "'path' must be of type string" in text
    assert client.call("run", command="x", minutes=31)[1]
    assert client.call("read", path="missing.txt")[1]


def test_run_blob_and_denial(project):
    client, root = project
    code = "for n in range(500): print('line', n)"
    text, bad = client.call("run", command=f'"{sys.executable}" -c "{code}"')
    assert not bad and text.startswith("exit 0") and "[cut:" in text
    blob = re.search(r"blob ([0-9a-f]{16})", text)[1]
    found, bad = client.call("blob", id=blob, grep=r"^line 250$")
    assert not bad and found == "line 250"
    assert client.call("blob", id=blob, start=2, limit=2)[0] == "line 1\nline 2"
    assert client.call("blob", id="0" * 16)[1]
    text, bad = client.call("run", command="exit 3")
    assert text.startswith("exit 3") and not bad
    (root / ".env").write_text("KEY=1", encoding="utf-8")
    text, bad = client.call("read", path=".env")
    assert bad and text.startswith("denied")
    log = (root / ".greenlatch" / "events.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in log]
    assert {"tool", "denied"} <= {e["type"] for e in events}
    assert all("KEY=1" not in json.dumps(e) for e in events)


def test_run_leaves_git_state_to_the_loop(tmp_path, monkeypatch):
    from greenlatch.mcp import Denied, Server

    server = Server(tmp_path, None)
    monkeypatch.setenv("GREENLATCH_MODE", "edit")
    with pytest.raises(Denied, match="greenlatch manages"):
        server.tool_run("git stash pop")
    monkeypatch.delenv("GREENLATCH_MODE")
    assert "greenlatch manages" not in server.tool_run("git stash list")


def test_read_mode_refuses_writes(tmp_path):
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    client = Client(tmp_path, GREENLATCH_MODE="read")
    for name, args in (("run", {"command": "echo hi"}), ("check", {}),
                       ("edit", {"path": "a.txt", "edits": []})):  # fmt: skip
        text, bad = client.call(name, **args)
        assert bad and "read-only" in text
    assert not client.call("read", path="a.txt")[1]
    client.close()


def test_check_and_consult(project):
    client, root = project
    assert "no checks configured" in client.call("check")[0]
    assert "no host to ask" in client.call("consult", question="hi")[0]
    fake = root / "fake.py"
    fake.write_text("import sys; print('answer:', sys.stdin.read().strip())", encoding="utf-8")
    ok = f'"{sys.executable}" -c "pass"'
    fail = f'"{sys.executable}" -c "print(7); raise SystemExit(1)"'
    toml = f"[hosts]\nreview = 'fake'\n[host.fake]\ncmd = [{q(sys.executable)}, {q(str(fake))}]\n"
    (root / "greenlatch.toml").write_text(toml + f"[checks]\na = {q(ok)}\n", encoding="utf-8")
    text, bad = client.call("check")
    assert not bad and text.startswith("pass")
    (root / "greenlatch.toml").write_text(toml + f"[checks]\na = {q(fail)}\n", encoding="utf-8")
    text, _ = client.call("check")
    assert text.startswith("fail") and "7" in text
    text, bad = client.call("consult", question="why?")
    assert not bad and text.strip() == "answer: why?"
    assert client.call("consult", question="x", host="nope")[1]


def test_ping_during_long_run_and_clean_exit(project):
    client, _ = project
    marker = "kill_me_marker"
    command = f'"{sys.executable}" -c "import time; time.sleep(60) # {marker}"'
    client.send("tools/call", {"name": "run", "arguments": {"command": command}})
    time.sleep(1)
    started = time.monotonic()
    assert client.ask("ping")["result"]
    assert time.monotonic() - started < 3
    time.sleep(0.5)
    assert client.close() == 0  # stdin closed: the 60 s child must be killed, not awaited


def test_a_reply_during_shutdown_does_not_crash_the_server(tmp_path):
    code = """
import threading
from pathlib import Path
from greenlatch import mcp
def close(self):
    def write():
        while True:
            self.send({"x": "y" * 5000})
    for _ in range(4):
        threading.Thread(target=write, daemon=True).start()
mcp.Server.close = close
mcp.serve(Path("."))
"""
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, input=b"", timeout=30,
                          env={**os.environ, "PYTHONPATH": SRC}, capture_output=True)  # fmt: skip
    assert done.returncode == 0, done.stderr[-500:]


def test_torn_ledger_still_gets_a_reply(project):
    client, root = project
    client.call("read", path="a.txt")
    with open(root / ".greenlatch" / "events.jsonl", "ab") as handle:
        handle.write(b'{"seq": 9, "ts"')
    text, error = client.call("read", path="a.txt")
    assert "one" in text and not error
    assert (root / ".greenlatch" / "events.jsonl").read_bytes().endswith(b"\n")


def test_ledger_failure_still_gets_a_reply(project):
    client, root = project
    (root / ".greenlatch" / "events.jsonl").unlink(missing_ok=True)
    (root / ".greenlatch" / "events.jsonl").mkdir()  # every ledger write now fails
    reply = client.ask("tools/call", {"name": "read", "arguments": {"path": "a.txt"}})
    assert reply["result"]["content"][0]["text"].startswith("1:")
    assert client.ask("ping")["result"] == {"resultType": "complete"}


@pytest.mark.parametrize("method", ["initialize", "tools/call", "tools/list", "ping"])
def test_malformed_params_get_invalid_params(project, method):
    client, _ = project
    assert client.ask(method, [1])["error"]["code"] == -32602
    assert client.ask("ping")["result"] == {"resultType": "complete"}


def test_unhashable_tool_name_gets_a_reply(project):
    client, _ = project
    assert client.ask("tools/call", {"name": ["read"]})["error"]["code"] == -32602
    assert client.ask("tools/call", {"name": "read", "arguments": [1]})["result"]["isError"]


def test_notifications_get_no_reply(project):
    client, _ = project
    client.send("tools/call", {"name": "read", "arguments": {"path": "a.txt"}}, id=None)
    client.send("initialize", [1], id=None)
    assert client.ask("ping")["result"] == {"resultType": "complete"}


def test_read_and_edit_count_a_lone_carriage_return_alike(project):
    client, root = project
    (root / "cr.txt").write_bytes(b"x\rx\nx\nend\n")
    text, _ = client.call("read", path="cr.txt")
    assert text.count("\n") == 2  # three lines: the lone CR stays inside the first
    at = text.split("\n")[1].split("|")[0]
    client.call("edit", path="cr.txt", edits=[{"op": "replace", "at": at, "text": "CHANGED"}])
    assert (root / "cr.txt").read_bytes() == b"x\rx\nCHANGED\nend\n"
