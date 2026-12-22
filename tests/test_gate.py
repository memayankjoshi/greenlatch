import json
import os
import subprocess
import sys
import threading
import time

import pytest

from greenlatch.gate import CANCEL, ConfigError, Guard, load, matches, run_checks
from greenlatch.ledger import Ledger


def py(tmp_path, name, code):
    """A command line that runs `code` with this interpreter, quoted for cmd.exe and sh."""
    script = tmp_path / f"{name}.py"
    script.write_text(code, encoding="utf-8")
    return f'"{sys.executable}" "{script}"'


# ---------------------------------------------------------------- config

def write(tmp_path, text):
    (tmp_path / "greenlatch.toml").write_text(text, encoding="utf-8")
    return load(tmp_path)


def test_missing_file_gives_defaults(tmp_path):
    config = load(tmp_path)
    assert config.checks == {} and config.limits.attempts == 3 and config.build == ("claude",)
    assert config.rules.frozen == ()


def test_full_config(tmp_path):
    config = write(tmp_path, """
[checks]
test = "pytest -q"
[limits]
attempts = 2
minutes = 5
usd = 1.5
[hosts]
build = ["claude", "codex"]
review = "codex"
[policy]
deny = ["rm -rf"]
frozen = ["golden/**"]
[host.mytool]
cmd = ["mytool", "-p", "{prompt}"]
[[task]]
id = "login"
goal = "Add rate limiting"
check = "pytest x"
thaw = ["tests/test_login.py"]
""")
    assert config.checks == {"test": "pytest -q"}
    assert (config.limits.attempts, config.limits.usd) == (2, 1.5)
    assert config.limits.silence == 10.0
    assert config.build == ("claude", "codex") and config.review == "codex"
    assert config.rules.deny == ("rm -rf",) and config.rules.frozen == ("golden/**",)
    assert config.hosts == {"mytool": ["mytool", "-p", "{prompt}"]}
    assert config.tasks[0].thaw == ("tests/test_login.py",) and config.tasks[0].check == "pytest x"


@pytest.mark.parametrize("text, key", [
    ("[bogus]\na = 1", "bogus"),
    ("[limits]\nspeed = 1", "limits].speed"),
    ("[limits]\nattempts = 'x'", "limits].attempts"),
    ("[limits]\nattempts = 1.5", "limits].attempts"),
    ("[checks]\ntest = ''", "checks].test"),
    ("[checks]\ntest = 3", "checks].test"),
    ("[hosts]\nbuild = 3", "hosts].build"),
    ("[policy]\ndeny = ['(']", "policy].deny"),
    ("[host.x]\ncmd = 'a'", "host.x"),
    ("[[task]]\nid = 'Bad Id'\ngoal = 'g'", "id"),
    ("[[task]]\nid = '../x'\ngoal = 'g'", "id"),
    ("[[task]]\nid = 'a'\ngoal = 'g'\n[[task]]\nid = 'a'\ngoal = 'g'", "duplicate"),
    ("[[task]]\nid = 'a'\ngoal = 'g'\ncheck = ''", "check"),
    ("[[task]]\nid = 'a'\ngoal = 'g'\nextra = 1", "extra"),
    ("[[task]]\nid = 'a'", "goal"),
    ("not toml [", "greenlatch.toml"),
])
def test_config_errors_name_the_key(tmp_path, text, key):
    with pytest.raises(ConfigError, match=key):
        write(tmp_path, text)


# ---------------------------------------------------------------- checks

def test_pass_fail_and_first_failure_stops(tmp_path):
    ledger = Ledger(tmp_path)
    marker = tmp_path / "ran"
    checks = {
        "ok": py(tmp_path, "ok", "print('fine')"),
        "bad": py(tmp_path, "bad", "import sys; print('boom'); sys.exit(3)"),
        "never": py(tmp_path, "never", f"open({str(marker)!r}, 'w').close()"),
    }
    result = run_checks(tmp_path, checks, ledger, 1)
    assert not result.ok and result.name == "bad" and result.code == 3 and "boom" in result.output
    assert not marker.exists()
    events = list(ledger.events("check"))
    assert [e["data"]["name"] for e in events] == ["ok", "bad"]
    assert "boom" in ledger.get(events[1]["data"]["blob"])

    del checks["bad"], checks["never"]
    result = run_checks(tmp_path, checks, ledger, 1)
    assert result.ok and result.signature == "" and "fine" in result.output


def test_empty_checks_raise(tmp_path):
    with pytest.raises(ConfigError):
        run_checks(tmp_path, {}, Ledger(tmp_path), 1)


def test_env_stdin_and_merged_stderr(tmp_path):
    code = "import os, sys; print(os.environ['CI']); print(repr(sys.stdin.read()), file=sys.stderr)"
    cmd = py(tmp_path, "env", code)
    result = run_checks(tmp_path, {"e": cmd}, Ledger(tmp_path), 1)
    assert result.ok and "1" in result.output and "''" in result.output


def test_signature_ignores_volatile_parts(tmp_path):
    code = (
        "import sys, time, random\n"
        "print('\\x1b[31mFAILED\\x1b[0m test_x - assert 1 == 2')\n"
        "print('obj at 0x%x' % random.randrange(1 << 40))\n"
        "print('2025-01-0%d 10:00:0%d' % (random.randrange(1, 9), random.randrange(9)))\n"
        "print('1 failed in %.2fs' % random.random())\n"
        "sys.exit(1)\n"
    )
    cmd = py(tmp_path, "flaky", code)
    first = run_checks(tmp_path, {"t": cmd}, Ledger(tmp_path), 1)
    second = run_checks(tmp_path, {"t": cmd}, Ledger(tmp_path), 1)
    diff = py(tmp_path, "o", "import sys; print('different'); sys.exit(1)")
    other = run_checks(tmp_path, {"t": diff}, Ledger(tmp_path), 1)
    assert first.signature and first.signature == second.signature != other.signature


def test_timeout_kills_tree_and_does_not_hang_on_inherited_stdout(tmp_path):
    child = tmp_path / "pid.txt"
    code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child)!r}, 'w').write(str(p.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    start = time.monotonic()
    result = run_checks(tmp_path, {"slow": py(tmp_path, "slow", code)}, Ledger(tmp_path), 0.05)
    assert time.monotonic() - start < 15
    assert not result.ok and result.code is None and "started" in result.output


def test_exit_with_lingering_grandchild_returns_promptly(tmp_path):
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'])\n"
        "print('done')\n"
    )
    start = time.monotonic()
    result = run_checks(tmp_path, {"t": py(tmp_path, "g", code)}, Ledger(tmp_path), 1)
    assert result.ok and time.monotonic() - start < 3


# ---------------------------------------------------------------- guard

def put(root, rel, data=b"x"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_modified_and_deleted_restored_byte_exact(tmp_path):
    original = b"def test_a():\r\n    assert 1\r\n\xff\xfe"
    a = put(tmp_path, "tests/test_a.py", original)
    b = put(tmp_path, "pkg/mod_test.go", b"package x\n")
    other = put(tmp_path, "src/app.py", b"code")
    guard = Guard(tmp_path, ["tests/**", "**/*_test.go"])
    a.write_bytes(b"pass\n")
    b.unlink()
    other.write_bytes(b"changed")
    assert guard.restore() == ["pkg/mod_test.go", "tests/test_a.py"]
    assert a.read_bytes() == original and b.read_bytes() == b"package x\n"
    assert other.read_bytes() == b"changed"
    assert guard.restore() == []


def test_new_test_kept_new_runner_config_removed(tmp_path):
    put(tmp_path, "tests/test_a.py")
    guard = Guard(tmp_path, ["tests/**", "conftest.py"])
    new_test = put(tmp_path, "tests/test_new.py")
    conftest = put(tmp_path, "tests/conftest.py")
    jest = put(tmp_path, "web/jest.config.js")
    assert guard.restore() == ["tests/conftest.py", "web/jest.config.js"]
    assert new_test.exists() and not conftest.exists() and not jest.exists()


def test_guard_always_includes_defaults_plus_extra_globs(tmp_path):
    t = put(tmp_path, "tests/test_a.py", b"old")
    g = put(tmp_path, "golden/a.txt", b"old")
    guard = Guard(tmp_path, ["golden/**"])
    t.write_bytes(b"new")
    g.write_bytes(b"new")
    assert guard.restore() == ["golden/a.txt", "tests/test_a.py"]


def test_thawed_file_kept_and_pycache_ignored(tmp_path):
    keep = put(tmp_path, "tests/test_login.py", b"old")
    put(tmp_path, "tests/test_other.py", b"old")
    guard = Guard(tmp_path, ["tests/**"], thaw=["tests/test_login.py"])
    keep.write_bytes(b"new")
    put(tmp_path, "tests/__pycache__/test_other.cpython-311.pyc", b"junk")
    put(tmp_path, "tests/stale.pyc", b"junk")
    assert guard.restore() == []
    assert keep.read_bytes() == b"new"


@pytest.mark.parametrize("path, glob, expected", [
    ("tests/a/b.py", "tests/**", True),
    ("tests/a.py", "tests/**", True),
    ("xtests/a.py", "tests/**", False),
    ("a.py", "**/*.py", True),
    ("x/y/a.py", "**/*.py", True),
    ("x/a.pyc", "**/*.py", False),
    ("a/b.py", "*.py", False),
    ("a.test.tsx", "**/*.test.{js,tsx}", True),
    ("web/a.test.ts", "**/*.test.{js,tsx}", False),
    ("a/__tests__/b/c.js", "**/__tests__/**", True),
    ("src/FooTest.java", "**/*Test.java", True),
    ("jest.config.mjs", "jest.config.*", True),
    ("greenlatch.toml", "greenlatch.toml", True),
    ("greenlatch_toml", "greenlatch.toml", False),
    ("a.b", "a?b", True),
    ("a/b", "a?b", False),
])
def test_glob_table(path, glob, expected):
    assert matches(path, [glob]) is expected


def test_default_frozen_covers_common_layouts():
    from greenlatch.gate import DEFAULT_FROZEN

    paths = ["tests/x.py", "pkg/test_x.py", "a/b_test.go", "src/a.spec.ts", "conftest.py"]
    for path in [*paths, "greenlatch.toml", "x/__snapshots__/a.snap"]:
        assert matches(path, DEFAULT_FROZEN), path
    assert not matches("src/app.py", DEFAULT_FROZEN)


def test_guard_scales_to_a_large_tree(tmp_path):
    for i in range(40):
        d = tmp_path / f"d{i}"
        d.mkdir()
        for j in range(100):
            (d / f"f{j}.txt").write_bytes(b"x")
    start = time.monotonic()
    Guard(tmp_path, ["tests/**", "**/*_test.go"]).restore()
    assert time.monotonic() - start < 10  # normally well under 1 s; loaded CI machines vary


def test_guard_restores_over_a_folder_and_over_a_file_in_the_way(tmp_path):
    (tmp_path / "tests" / "sub").mkdir(parents=True)
    (tmp_path / "tests" / "test_a.py").write_bytes(b"a")
    (tmp_path / "tests" / "sub" / "test_b.py").write_bytes(b"b")
    guard = Guard(tmp_path, [])
    (tmp_path / "tests" / "test_a.py").unlink()
    (tmp_path / "tests" / "test_a.py").mkdir()
    (tmp_path / "tests" / "sub" / "test_b.py").unlink()
    (tmp_path / "tests" / "sub").rmdir()
    (tmp_path / "tests" / "sub").write_bytes(b"not a folder")
    assert guard.restore() == ["tests/sub/test_b.py", "tests/test_a.py"]
    assert (tmp_path / "tests" / "test_a.py").read_bytes() == b"a"
    assert (tmp_path / "tests" / "sub" / "test_b.py").read_bytes() == b"b"


def test_guard_does_not_write_through_a_link(tmp_path):
    root, outside = tmp_path / "repo", tmp_path / "outside"
    (root / "tests").mkdir(parents=True)
    outside.mkdir()
    (root / "tests" / "test_a.py").write_bytes(b"a")
    guard = Guard(root, [])
    (root / "tests" / "test_a.py").unlink()
    (root / "tests").rmdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "tests"), str(outside)], check=True)
    else:
        (root / "tests").symlink_to(outside, target_is_directory=True)
    assert guard.restore() == ["tests/test_a.py"]
    assert list(outside.iterdir()) == []
    assert (root / "tests" / "test_a.py").read_bytes() == b"a"


def test_guard_removes_new_npm_hooks_and_new_runner_config(tmp_path):
    path = tmp_path / "package.json"
    path.write_text(json.dumps({"scripts": {"test": "jest"}}))
    guard = Guard(tmp_path, [], (), ["npm test"])
    path.write_text(json.dumps({"scripts": {"test": "jest", "pretest": "exit 0", "other": "x"}}))
    (tmp_path / ".pytest.ini").write_text("[pytest]")
    (tmp_path / "pytest.toml").write_text("")
    (tmp_path / "vitest.workspace.ts").write_text("")
    assert guard.restore() == [".pytest.ini", "package.json (scripts)", "pytest.toml",
                               "vitest.workspace.ts"]  # fmt: skip
    assert json.loads(path.read_text())["scripts"] == {"test": "jest", "other": "x"}


def test_guard_freezes_build_files_of_nox_rake_and_task(tmp_path):
    names = ("noxfile.py", "Rakefile", "Taskfile.yml")
    for name in names:
        (tmp_path / name).write_text("orig")
    guard = Guard(tmp_path, [], (), ["nox -s t", "rake test", "task test"])
    for name in names:
        (tmp_path / name).write_text("changed")
    assert guard.restore() == sorted(names)


def test_a_running_check_stops_when_cancelled(tmp_path):
    ledger = Ledger(tmp_path)
    slow = py(tmp_path, "slow", "import time\ntime.sleep(30)")
    timer = threading.Timer(0.5, CANCEL.set)
    timer.start()
    try:
        start = time.monotonic()
        result = run_checks(tmp_path, {"t": slow}, ledger, 5)
    finally:
        timer.cancel()
        CANCEL.clear()
    assert not result.ok and time.monotonic() - start < 10 and "interrupted" in result.output


def test_guard_leaves_files_git_already_ignored_alone(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("env312/\ntests/out/\nlocal.cfg\n")
    for name in ("env312/numpy/conftest.py", "tests/out/junit.xml", "local.cfg"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"1")
    guard = Guard(tmp_path, ["local.cfg"])
    (tmp_path / "tests/out/junit.xml").write_bytes(b"2")  # rewritten by every test run
    (tmp_path / "local.cfg").write_bytes(b"2")  # ignored, but the user froze it by name
    (tmp_path / ".gitignore").write_text("conftest.py\n")  # ignoring it later must not help
    (tmp_path / "conftest.py").write_bytes(b"cheat")
    assert guard.restore() == ["conftest.py", "local.cfg"]
    assert (tmp_path / "env312/numpy/conftest.py").exists()
    assert (tmp_path / "tests/out/junit.xml").read_bytes() == b"2"
