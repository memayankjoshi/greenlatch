import json
import sys
import time

import pytest
from test_hosts import sample
from test_loop import GOOD, Env, git

from greenlatch import hosts, quota
from greenlatch.cli import main
from greenlatch.gate import Config, Limits
from greenlatch.loop import run

HOUR = 3600


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    (tmp_path / "home").mkdir()


def event(status="rejected", window="five_hour", resets=HOUR, used=1.0):
    at = time.time() + resets
    return {"status": status, "rateLimitType": window, "resetsAt": at,
            "unifiedWindows": {"five_hour": {"utilization": used, "resetsAt": at}}}  # fmt: skip


def test_recorded_output_gives_both_windows():
    reading = hosts.Claude().parse(sample("claude")).quota
    assert reading == {
        "windows": {"five_hour": [0.65, 1797966000], "seven_day": [0.21, 1798480800]},
        "blocked_until": None,
    }


@pytest.mark.parametrize(
    "info, blocked",
    [
        (event(), True),
        (event("allowed"), False),  # at 100% but still served, e.g. from paid extra usage
        (event(resets=-1), False),  # the reset time has passed
        (event(window="seven_day_opus"), False),  # other models still work
    ],
)
def test_only_a_current_shared_limit_blocks(info, blocked):
    quota.save("claude", quota.from_claude(info))
    assert bool(quota.used_up_until("claude")) is blocked


def test_no_reading_or_a_damaged_file_never_blocks(tmp_path):
    assert quota.used_up_until("claude") is None
    path = tmp_path / "home" / ".greenlatch" / "quota.json"
    path.parent.mkdir()
    path.write_text("{broken")
    assert quota.used_up_until("claude") is None


@pytest.mark.parametrize("info", [None, "x", {}, {"unifiedWindows": {"five_hour": None}}])
def test_unexpected_events_are_ignored(info):
    assert quota.from_claude(info) is None


def test_older_claude_reports_one_window_without_usage():
    info = {"status": "allowed", "rateLimitType": "five_hour", "resetsAt": 99}
    assert quota.from_claude(info)["windows"] == {"five_hour": [None, 99]}


def fake_claude(monkeypatch, env, code):
    """Make the real Claude adapter start a script, so its parsing and quota handling run."""
    program, script = env.host("claude", code)
    monkeypatch.setattr(hosts.shutil, "which", lambda name: program)
    monkeypatch.setattr(hosts.Claude, "command", lambda *a: [script])


def test_run_skips_claude_after_it_reports_being_used_up(tmp_path, monkeypatch):
    env = Env(tmp_path)
    result = {"type": "result", "subtype": "success", "is_error": True, "result": "limit reached"}
    lines = [{"type": "rate_limit_event", "rate_limit_info": event()}, result]
    fake_claude(monkeypatch, env, f"for e in json.loads({json.dumps(json.dumps(lines))!s}):\n"
                                  "    print(json.dumps(e))\n")  # fmt: skip
    config = Config(limits=Limits(attempts=3, minutes=2), build=("claude", "good"),
                    hosts={"good": env.host("good", GOOD + "\nprint('ok')")})  # fmt: skip

    def go(task):
        return run(env.work, config, env.ledger, [task], env.said.append)[0]

    first = go(env.task("t1"))
    git(env.work, "switch", "-q", "main")
    second = go(env.task("t2", "b.txt"))
    assert (first.status, first.host, second.status, second.host) == ("passed", "good") * 2
    assert len(env.prompts("claude")) == 1  # started for the first task only
    assert any("quota used up until" in line for line in env.said)


def test_a_custom_host_named_claude_is_not_skipped(tmp_path):
    quota.save("claude", quota.from_claude(event()))
    config = Config(hosts={"claude": [sys.executable, "-c", "print('hi')"]})
    assert hosts.get("claude", config).run("x", tmp_path).text.strip() == "hi"


def test_quota_command(tmp_path, monkeypatch, capsys):
    (tmp_path / "greenlatch.toml").write_text(
        f"[host.mine]\ncmd = [{json.dumps(sys.executable)}]\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hosts.Host, "available", lambda self: self.name in ("claude", "mine"))
    assert main(["quota"]) == 0
    assert capsys.readouterr().out.split() == ["claude", "unknown", "mine", "unknown"]
    quota.save("claude", quota.from_claude(event("allowed", used=0.65)))
    assert main(["quota"]) == 0
    out = capsys.readouterr().out
    assert "available (read 0 min ago)" in out and "65% used, resets" in out
    quota.save("claude", quota.from_claude(event()))
    main(["quota"])
    assert "used up until" in capsys.readouterr().out
