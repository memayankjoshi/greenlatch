import json
import os
import sys
import time
from pathlib import Path

import pytest

from greenlatch import hosts
from greenlatch.gate import Config, ConfigError
from greenlatch.hosts import Usage

SAMPLES = Path(__file__).parent / "samples"


def sample(name):
    return (SAMPLES / f"{name}.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "host, usage, usd",
    [
        ("claude", Usage(14848, 0, 4), 0.0029714),
        ("codex", Usage(24763, 24448, 122), None),
        ("agy", Usage(10415, 8113, 657), None),
        ("opencode", Usage(11475, 0, 51), 0),
    ],
)
def test_parse_success(host, usage, usd):
    result = hosts.get(host, Config()).parse(sample(host))
    assert result.text.strip() == "ready"
    assert result.error is None and result.session
    assert result.usage == usage
    assert result.usd == (pytest.approx(usd) if usd is not None else None)


@pytest.mark.parametrize(
    "host, name, message",
    [("codex", "codex-error", "401"), ("opencode", "opencode-error", "API key")],
)
def test_parse_error(host, name, message):
    assert message in hosts.get(host, Config()).parse(sample(name)).error


@pytest.mark.parametrize("host", ["claude", "agy"])
def test_output_without_a_result_is_an_error(host):
    assert hosts.get(host, Config()).parse("not json\n{broken\n").error


def test_claude_error_flag_wins_over_success_subtype():
    event = {"type": "result", "subtype": "success", "is_error": True, "result": "rate limited"}
    assert hosts.Claude().parse(json.dumps(event)).error == "rate limited"


def test_claude_resume_reports_only_the_new_cost():
    host = hosts.Claude()
    event = {"type": "result", "subtype": "success", "session_id": "s", "result": "x"}
    first = host.parse(json.dumps({**event, "total_cost_usd": 0.5}))
    second = host.parse(json.dumps({**event, "total_cost_usd": 0.7}))
    assert (first.usd, second.usd) == (0.5, pytest.approx(0.2))


def test_spec_parsing():
    config = Config(hosts={"mine": ["mytool", "{prompt}"]})
    assert str(hosts.get("opencode:openai/gpt-x#high", config)) == "opencode:openai/gpt-x#high"
    assert hosts.get("claude#low", config).effort == "low"
    assert hosts.get("mine", config).program == "mytool"
    with pytest.raises(ConfigError, match="unknown host"):
        hosts.get("nope", config)


@pytest.mark.parametrize("host", list(hosts.BUILTIN))
@pytest.mark.parametrize("mode", ["read", "web"])
def test_read_modes_never_grant_writes(host, mode, tmp_path):
    line = " ".join(hosts.get(host, Config()).command(mode, None, None, tmp_path))
    for grant in ("workspace-write", "acceptEdits", "accept-edits", "--auto", "Bash", "Edit,"):
        assert grant not in line
    assert "dangerously" not in line and "bypass" not in line


def custom(tmp_path, code, *args):
    script = tmp_path / "agent.py"
    script.write_text(code, encoding="utf-8")
    return hosts.get("x", Config(hosts={"x": [sys.executable, str(script), *args]}))


def test_custom_host_gets_the_prompt_on_stdin_or_as_argument(tmp_path):
    prompt = 'say "hi" & 100% ünïcode'
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    assert custom(tmp_path, code).run(prompt, tmp_path).text == prompt
    code = "import sys; sys.stdout.buffer.write(sys.argv[1].encode())"
    assert custom(tmp_path, code, "{prompt}").run(prompt, tmp_path).text == prompt


def test_host_is_told_its_own_folder_not_the_callers(tmp_path, monkeypatch):
    monkeypatch.setenv("PWD", "/somewhere/else")
    host = custom(tmp_path, "import os, sys; sys.stdin.read(); print(os.environ['PWD'])")
    assert host.run("x", tmp_path).text.strip() == str(tmp_path.resolve())


def test_a_failing_host_reports_its_stderr(tmp_path):
    result = custom(tmp_path, "import sys; sys.exit('no credits')").run("x", tmp_path)
    assert "no credits" in result.error


def test_silence_and_time_limits_stop_the_host(tmp_path):
    quiet = custom(tmp_path, "import time; time.sleep(60)")
    assert "no output" in quiet.run("x", tmp_path, silence=0.5).error
    assert "time limit" in quiet.run("x", tmp_path, seconds=0.5).error


def test_a_background_child_does_not_block_the_result(tmp_path):
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'])\n"
        "print('done')"
    )
    result = custom(tmp_path, code).run("x", tmp_path)
    assert result.text.strip() == "done" and result.seconds < 10


def test_nesting_is_capped(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLATCH_DEPTH", str(hosts.MAX_DEPTH))
    assert "nested" in custom(tmp_path, "print(1)").run("x", tmp_path).error


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
def test_leftover_background_process_is_killed_after_a_clean_exit(tmp_path):
    host = hosts.Custom("x", ["sh", "-c", "(sleep 1; touch late.txt) & echo done"])
    result = host.run("go", tmp_path)
    assert result.text.strip() == "done"
    time.sleep(2)
    assert not (tmp_path / "late.txt").exists()
