import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from greenlatch.cli import main


@pytest.fixture
def project(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.com")
    agent = tmp_path / "agent.py"
    agent.write_text("import pathlib; pathlib.Path('done.txt').write_text('x'); print('ok')")
    checker = "import pathlib,sys; sys.exit(not pathlib.Path('done.txt').exists())"
    (tmp_path / "verify.py").write_text(checker)
    exe = sys.executable.replace("\\", "/")
    (tmp_path / "greenlatch.toml").write_text(
        f'[checks]\nunit = \'"{exe}" verify.py\'\n[hosts]\nbuild = ["fake"]\n'
        f'[host.fake]\ncmd = ["{exe}", "agent.py"]\n'
    )
    git("add", "-A")
    git("commit", "-qm", "start")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_run_check_and_log(project, capsys):
    assert main(["check"]) == 1
    assert "FAILED unit" in capsys.readouterr().out
    assert main(["run", "create done.txt"]) == 0
    assert "PASSED   create-done-txt by fake  1 attempt(s)" in capsys.readouterr().out
    assert main(["check"]) == 0
    assert main(["log"]) == 0
    out = capsys.readouterr().out
    assert "passed   create-done-txt" in out and "1 run(s) not reported" in out
    assert main(["log", "--last"]) == 0
    assert "create done.txt" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv, message",
    [
        (["run"], "no goal"),
        (["run", "--task", "nope"], "no task 'nope'"),
        (["run", "x", "--task", "y"], "not both"),
        (["run", "--thaw", "a"], "go with a goal"),
        (["run", "x", "--hosts", "nope"], "unknown host"),
        (["race", "x"], "at least two hosts"),
        (["init", "--hosts", "fake"], "unknown host"),
    ],
)
def test_bad_input_is_a_message_not_a_traceback(project, capsys, argv, message):
    assert main(argv) == 2
    assert message in capsys.readouterr().err


def test_doctor(project, capsys):
    assert main(["doctor"]) == 0
    assert "found    fake" in capsys.readouterr().out


def test_hook_reads_utf8_whatever_the_console_code_page(tmp_path):
    toml = '[policy]\nfrozen = ["d\u00e9j\u00e0.md"]\n'
    (tmp_path / "greenlatch.toml").write_text(toml, encoding="utf-8")
    spec = tmp_path / "d\u00e9j\u00e0.md"
    spec.write_text("x")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(tmp_path),
               "tool_input": {"file_path": str(spec)}}  # fmt: skip
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    data = json.dumps(payload, ensure_ascii=False).encode()
    r = subprocess.run([sys.executable, "-m", "greenlatch", "hook", "claude"], env=env, check=False,
                       input=data, capture_output=True)  # fmt: skip
    assert b'"deny"' in r.stdout


def test_log_reports_a_torn_tail(project, capsys):
    assert main(["check"]) == 1
    with open(project / ".greenlatch" / "events.jsonl", "ab") as handle:
        handle.write(b'{"seq"')
    capsys.readouterr()
    assert main(["log"]) == 1
    assert "incomplete or changed" in capsys.readouterr().out
