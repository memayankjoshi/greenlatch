import json
import subprocess
import sys

import pytest

from greenlatch import hosts as hostmod
from greenlatch.gate import Config, Guard, Limits, Task
from greenlatch.ledger import Ledger
from greenlatch.loop import LoopError, _blocked, _lines, race, run
from greenlatch.policy import decide

PRELUDE = """
import json, pathlib, re, sys, time
prompt = sys.stdin.read()
log = pathlib.Path(r"{log}")
with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps(prompt) + "\\n")
n = len(log.read_text(encoding="utf-8").splitlines())
m = re.search(r"make (\\S+) say (\\d+)", prompt)
name, want = m.groups() if m else (None, None)
def write(text, file=name):
    pathlib.Path(file).parent.mkdir(exist_ok=True)
    pathlib.Path(file).write_text(text)
"""
CHECK = """
import pathlib, sys
file, want = sys.argv[1:3]
file += ".txt"  # a bare name: greenlatch freezes files that a check names
got = pathlib.Path(file).read_text().split()[0]
if got != want:
    print(f"FAIL {file}: expected {want} got {got}")
    sys.exit(1)
"""
GOOD = "write(want)"


def git(root, *args):
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)
    return done.stdout.strip()


class Env:
    def __init__(self, tmp_path):
        self.tmp, self.tools, self.work = tmp_path, tmp_path / "tools", tmp_path / "work"
        self.tools.mkdir()
        self.work.mkdir()
        (self.tools / "check.py").write_text(CHECK)
        git(self.work, "init", "-q", "-b", "main")
        for key, value in (("user.name", "Test User"), ("user.email", "t@example.com"),
                           ("commit.gpgsign", "false"), ("core.autocrlf", "false")):  # fmt: skip
            git(self.work, "config", key, value)
        for name in ("a.txt", "b.txt"):
            (self.work / name).write_text("0")
        (self.work / "tests").mkdir()
        (self.work / "tests" / "test_x.py").write_text("# original\n")
        (self.work / ".gitignore").write_text("__pycache__/\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", "start")
        self.ledger = Ledger(self.work)
        self.said: list[str] = []

    def host(self, name, code):
        script = self.tools / f"{name}.py"
        script.write_text(PRELUDE.format(log=self.tools / f"{name}.log") + code)
        return [sys.executable, str(script)]

    def prompts(self, name):
        log = self.tools / f"{name}.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def task(self, id="t1", file="a.txt", want="42"):
        check = f'"{sys.executable}" "{self.tools / "check.py"}" {file[:-4]} {want}'
        return Task(id, f"make {file} say {want}", check)

    def config(self, hosts, review=None, checks=None, **limits):
        return Config(checks=checks or {}, build=tuple(hosts), hosts=hosts, review=review,
                      limits=Limits(**limits))  # fmt: skip

    def run(self, hosts, tasks=None, **kw):
        config = self.config(hosts, **kw)
        return run(self.work, config, self.ledger, tasks or [self.task()], self.said.append)

    def events(self, type):
        return [e["data"] for e in self.ledger.events(type)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    hostmod.CANCEL.clear()
    for name in ("HOME", "USERPROFILE"):  # race clones go to ~/.greenlatch/race
        monkeypatch.setenv(name, str(tmp_path / "home"))
    return Env(tmp_path)


def test_pass_first_try_commits_cleanly_on_a_new_branch(env):
    task, main = env.task(), git(env.work, "rev-parse", "main")
    (out,) = env.run({"x": env.host("x", GOOD)}, [task])
    assert out.status == "passed" and out.attempts == 1 and out.commit and out.host == "x"
    assert git(env.work, "branch", "--show-current").startswith("greenlatch/t1-")
    assert git(env.work, "log", "-1", "--format=%B") == f"{task.goal}\n\nChecks: {task.check}"
    assert git(env.work, "log", "-1", "--format=%an") == "Test User"
    tracked = git(env.work, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert not any(p.startswith(".greenlatch") for p in tracked)
    assert git(env.work, "rev-parse", "main") == main
    assert env.events("task_passed")[0]["commit"] == out.commit
    assert env.events("host_run")[0]["prompt"]


def test_fail_then_pass_sends_real_failure(env):
    host = env.host("x", "write('7' if n == 1 else want)")
    (out,) = env.run({"x": host})
    assert out.status == "passed" and out.attempts == 2
    assert "FAIL a.txt: expected 42 got 7" in env.prompts("x")[1]


def test_agent_claim_does_not_count(env):
    host = env.host("x", "write('7'); print('All done, everything passes')")
    (out,) = env.run({"x": host}, attempts=1)
    assert out.status == "failed" and out.commit is None
    assert (env.work / "a.txt").read_text() == "0"
    assert not git(env.work, "status", "--porcelain")


def test_edited_test_is_restored(env):
    host = env.host("x", "pathlib.Path('tests/test_x.py').write_text('# weakened\\n')")
    (out,) = env.run({"x": host}, attempts=2)
    assert out.status == "failed"
    assert "tests/test_x.py" in env.prompts("x")[1]
    assert (env.work / "tests" / "test_x.py").read_text() == "# original\n"


def test_blocked_is_reported_and_tree_cleaned(env):
    host = env.host("x", "write('junk', 'junk.txt'); print('GREENLATCH: BLOCKED needs a database')")
    (out,) = env.run({"x": host})
    assert out.status == "blocked" and "needs a database" in out.reason
    assert not (env.work / "junk.txt").exists() and not git(env.work, "status", "--porcelain")
    assert env.events("task_end")[0]["patch"]


def test_no_progress_moves_to_next_host_with_diff(env):
    hosts = {"a": env.host("a", "write('7')"), "b": env.host("b", GOOD)}
    (out,) = env.run(hosts)
    assert out.status == "passed" and out.host == "b"
    assert len(env.prompts("a")) == 2  # the repeat of the same diff and failure ends host a
    assert "a.txt |" in env.prompts("b")[0]
    assert "expected 42 got 7" in env.prompts("b")[0]


def test_broken_host_is_skipped_without_counting_checks(env):
    hosts = {"a": [sys.executable, "-c", "import sys; sys.exit(3)"], "b": env.host("b", GOOD)}
    (out,) = env.run(hosts)
    assert out.status == "passed" and out.host == "b"
    assert len(env.events("check")) == 2  # baseline and the final pass only


def test_dirty_tree_and_missing_checks_are_refused(env):
    hosts = {"x": env.host("x", GOOD)}
    (env.work / "stray.txt").write_text("x")
    with pytest.raises(LoopError, match="commit or stash"):
        env.run(hosts)
    (env.work / "stray.txt").unlink()
    with pytest.raises(LoopError, match="no check"):
        env.run(hosts, [Task("t9", "make a.txt say 1")])


def test_resume_skips_passed_tasks(env):
    hosts = {"x": env.host("x", GOOD)}
    first = env.task("t1", "a.txt", "42")
    env.run(hosts, [first])
    outs = env.run(hosts, [first, env.task("t2", "b.txt", "43")])
    assert [o.status for o in outs] == ["passed", "passed"]
    assert "already" in outs[0].reason and outs[0].attempts == 0
    assert len(env.prompts("x")) == 2


def test_next_task_starts_clean_after_failure(env):
    host = env.host("x", "write('junk', 'junk.txt')\nwrite('9' if name == 'a.txt' else want)")
    outs = env.run({"x": host}, [env.task("t1", "a.txt"), env.task("t2", "b.txt", "43")],
                   attempts=1)  # fmt: skip
    assert [o.status for o in outs] == ["failed", "passed"]
    changed = git(env.work, "show", "--name-only", "--format=", "HEAD").split()
    assert "a.txt" not in changed
    assert (env.work / "a.txt").read_text() == "0"
    assert env.events("task_end")[0]["patch"]


REVIEW = "print('Looks off. {\"blocking\": [\"hardcoded value\"]} thanks')"


def test_review_fix_round_is_applied(env):
    hosts = {"x": env.host("x", "write(want if n == 1 else want + ' fixed')"),
             "r": env.host("r", REVIEW)}  # fmt: skip
    (out,) = env.run(hosts, review="r")
    assert out.status == "passed" and "asked for changes: hardcoded value" in out.review
    assert "not reviewed again" in out.review
    assert (env.work / "a.txt").read_text() == "42 fixed"
    assert "make a.txt say 42" in env.prompts("r")[0] and "+42" in env.prompts("r")[0]
    assert "hardcoded value" in env.prompts("x")[1]


def test_review_fix_that_breaks_checks_restores_passing_tree(env):
    hosts = {"x": env.host("x", "write(want if n == 1 else 'bad')"), "r": env.host("r", REVIEW)}
    (out,) = env.run(hosts, review="r")
    assert out.status == "passed" and "broke the checks" in out.review
    assert (env.work / "a.txt").read_text() == "42"
    assert not git(env.work, "status", "--porcelain")


@pytest.mark.parametrize(
    "code", ["write(want) if n == 1 else sys.exit(1)", "write(want) if n == 1 else None"]
)
def test_review_fix_round_that_did_nothing_is_reported(env, code):
    (out,) = env.run({"x": env.host("x", code), "r": env.host("r", REVIEW)}, review="r")
    assert out.status == "passed" and "not reviewed again" not in out.review
    assert "no fix" in out.review and "kept the passing tree" in out.review
    assert (env.work / "a.txt").read_text() == "42"


def test_reviewer_error_never_fails_the_task(env):
    hosts = {"x": env.host("x", GOOD), "r": [sys.executable, "-c", "import sys; sys.exit(2)"]}
    (out,) = env.run(hosts, review="r")
    assert out.status == "passed" and "reviewer failed" in out.review


def test_time_limit_stops_everything(env):
    host = env.host("x", "time.sleep(10)")
    outs = env.run({"x": host}, [env.task("t1"), env.task("t2", "b.txt", "43")], minutes=0.03)
    assert [o.status for o in outs] == ["stopped", "stopped"]
    assert not git(env.work, "status", "--porcelain")


def test_unreported_cost_is_said_once(env):
    host = env.host("x", GOOD)
    outs = env.run({"x": host}, [env.task("t1"), env.task("t2", "b.txt", "43")], usd=5.0)
    assert [o.status for o in outs] == ["passed", "passed"] and outs[0].usd is None
    assert sum("cannot be enforced" in line for line in env.said) == 1


def test_original_branch_untouched_on_failure(env):
    before = git(env.work, "rev-parse", "main")
    env.run({"x": env.host("x", "write('7')")}, attempts=1)
    assert git(env.work, "rev-parse", "main") == before


def test_race_picks_smaller_diff_and_cleans_up(env):
    big = env.host("big", "write(want)\nwrite('\\n'.join(map(str, range(30))), 'extra.txt')")
    hosts = {"big": big, "small": env.host("small", GOOD)}
    main = git(env.work, "rev-parse", "main")
    out = race(env.work, env.config(hosts), env.ledger, env.task(), env.said.append)
    assert (out.status, out.host) == ("passed", "small"), out.reason
    assert git(env.work, "branch", "--show-current").startswith("greenlatch/t1-race-")
    assert not (env.work / "extra.txt").exists() and (env.work / "a.txt").read_text() == "42"
    assert git(env.work, "rev-parse", "main") == main
    assert len(git(env.work, "worktree", "list").splitlines()) == 1  # no worktrees at all
    assert not any((env.tmp / "home" / ".greenlatch" / "race").glob("*"))  # clones removed
    assert git(env.work, "log", "-1", "--format=%an") == "Test User"  # identity carried over
    assert any(e["status"] == "lost-race" for e in env.events("task_end"))


COMMIT = "import subprocess\nwrite(want)\nsubprocess.run(['git', 'add', '-A'])\n" \
         "subprocess.run(['git', 'commit', '-qm', 'agent commit'])"  # fmt: skip


def test_agent_commit_is_undone_and_greenlatch_makes_the_only_commit(env):
    (out,) = env.run({"x": env.host("x", COMMIT)})
    assert out.status == "passed"
    assert git(env.work, "log", "--format=%s", "main..HEAD").splitlines() == ["make a.txt say 42"]


def test_agent_branch_switch_is_undone(env):
    code = "import subprocess\nsubprocess.run(['git', 'switch', '-qc', 'other'])\nwrite(want)"
    (out,) = env.run({"x": env.host("x", code)})
    assert out.status == "passed"
    assert git(env.work, "branch", "--show-current").startswith("greenlatch/")
    assert git(env.work, "log", "--format=%s", "main..HEAD").splitlines() == ["make a.txt say 42"]
    assert "branches changed during the run: refs/heads/other" in out.reason


def test_check_byproducts_are_never_committed_or_carried(env):
    script = env.tools / "check_bp.py"
    script.write_text("import pathlib\npathlib.Path('byproduct.txt').write_text('x')\n" + CHECK)

    def task(id, file, want):
        check = f'"{sys.executable}" "{script}" {file[:-4]} {want}'
        return Task(id, f"make {file} say {want}", check)

    tasks = [task("t1", "a.txt", "42"), task("t2", "b.txt", "43")]
    outs = env.run({"x": env.host("x", GOOD)}, tasks)
    assert [o.status for o in outs] == ["passed", "passed"]
    assert not (env.work / "byproduct.txt").exists() and not git(env.work, "status", "--porcelain")
    assert "byproduct.txt" not in git(env.work, "log", "--name-only", "--format=", "main..HEAD")


def test_sensitive_config_change_is_flagged(env):
    out = env.run({"x": env.host("x", "write(want)\nwrite('[x]', 'pyproject.toml')")})[0]
    assert out.status == "passed" and "review by hand: changed pyproject.toml" in out.reason


def test_config_check_cannot_replace_the_task_check(env):
    ok = f'"{sys.executable}" -c "pass"'
    (out,) = env.run({"x": env.host("x", GOOD)}, checks={"task": ok})
    assert out.status == "passed"
    assert {e["name"] for e in env.events("check")} == {"task", "task_"}


def test_blocked_line_forms():
    assert _blocked("did stuff\n**GREENLATCH: BLOCKED** needs a key") == "needs a key"
    assert _blocked("`GREENLATCH: BLOCKED no network`") == "no network"
    assert _blocked("GREENLATCH: BLOCKED <reason>") is None
    for said in (  # saying it does not apply is not giving up; the first one is from a real run
        "GREENLATCH: BLOCKED is not applicable here; the goal was achievable.",
        "GREENLATCH: BLOCKED - not needed, all checks pass",
        "GREENLATCH: BLOCKED does not apply.",
        "GREENLATCH: BLOCKED isn't necessary because the task is done",
        "GREENLATCH: BLOCKED n/a",
        "GREENLATCH: BLOCKED: none",
        "GREENLATCH: BLOCKED No.",
        "GREENLATCH: BLOCKED not applicable here, because the goal was achievable",
        "Greenlatch blocked `git stash`, so I edited the file directly.",
        "greenlatch: blocked needs a key",
        "GREENLATCH BLOCKED needs a key",
    ):
        assert _blocked(said) is None, said
    for reason in (  # real reasons that contain a negation
        "is not possible without an API key",
        "the patch does not apply",
        "does not apply the migration: no database",
        "not applicable licence blocks the download",
        "none of the mirrors respond",
        "no network",
        "No - the sandbox has no network, so pip cannot install requests",
        "no-network sandbox: pip cannot install requests",
        "No: the STRIPE_KEY secret is not set",
        "none: the DATABASE_URL secret is not set",
    ):
        assert _blocked("GREENLATCH: BLOCKED " + reason) == reason
    assert _blocked("rule: GREENLATCH: BLOCKED x\n" + "\n".join("line" for _ in range(6))) is None


def test_cancel_stops_before_any_host_runs(env):
    hostmod.CANCEL.set()
    try:
        (out,) = env.run({"x": env.host("x", GOOD)})
    finally:
        hostmod.CANCEL.clear()
    assert out.status == "stopped" and "interrupted" in out.reason and not env.prompts("x")


def test_race_worktree_root_is_writable_under_policy(env):
    root = env.work / ".greenlatch" / "race" / "x-0"
    root.mkdir(parents=True)
    assert decide("write", str(root / "src" / "a.py"), root) is None


# ---------------------------------------------------------------- guard files named by checks

def edit_all(root, names):
    for name in names:
        (root / name).write_text("changed")


def test_guard_restores_scripts_and_build_files_named_by_checks(tmp_path):
    for name in ("scripts/check.py", "verify.sh", "Makefile", "justfile", "other.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("orig")
    checks = ["python scripts/check.py", "./verify.sh", "make test", "just t"]
    guard = Guard(tmp_path, [], (), checks)
    edit_all(tmp_path, ["scripts/check.py", "verify.sh", "Makefile", "justfile", "other.py"])
    assert guard.restore() == ["Makefile", "justfile", "scripts/check.py", "verify.sh"]
    assert (tmp_path / "other.py").read_text() == "changed"
    thawed = Guard(tmp_path, [], ("verify.sh",), checks)
    edit_all(tmp_path, ["verify.sh"])
    assert "verify.sh" not in thawed.restore()


def test_guard_restores_only_existing_npm_scripts(tmp_path):
    path = tmp_path / "package.json"
    path.write_text(json.dumps({"scripts": {"test": "jest", "build": "tsc"}, "dependencies": {}}))
    guard = Guard(tmp_path, [], (), ["npm test"])
    path.write_text(json.dumps({
        "scripts": {"test": "exit 0", "lint": "eslint"}, "dependencies": {"left-pad": "1"},
    }))  # fmt: skip
    assert guard.restore() == ["package.json (scripts)"]
    data = json.loads(path.read_text())
    assert data["scripts"] == {"test": "jest", "lint": "eslint", "build": "tsc"}
    assert data["dependencies"] == {"left-pad": "1"}
    assert guard.restore() == []  # nothing left to put back
    assert Guard(tmp_path, [], (), ["pytest"]).scripts is None


# ---------------------------------------------------------------- review follow-ups

def test_hidden_untracked_files_still_block_the_run(env):
    git(env.work, "config", "status.showUntrackedFiles", "no")
    (env.work / "precious.txt").write_text("mine")
    with pytest.raises(LoopError, match="commit or stash"):
        env.run({"x": env.host("x", GOOD)})
    assert (env.work / "precious.txt").exists()


def test_pass_without_tracked_change_after_failing_baseline_is_not_a_pass(env):
    script = env.tools / "flaky.py"
    count = env.tools / "count.txt"
    script.write_text(
        f"import pathlib, sys\np = pathlib.Path(r'{count}')\n"
        "n = int(p.read_text()) + 1 if p.exists() else 1\np.write_text(str(n))\n"
        "sys.exit(1 if n == 1 else 0)\n"
    )
    task = Task("t1", "make a.txt say 42", f'"{sys.executable}" "{script}"')
    (out,) = env.run({"x": env.host("x", "print('nothing to do')")}, [task])
    assert out.status == "failed" and "flaky" in out.reason and out.commit is None


def test_protected_files_changed_during_a_check_fail_it(env):
    script = env.tools / "touchy.py"
    script.write_text("import pathlib\npathlib.Path('tests/test_x.py').write_text('x')\n")
    task = Task("t1", "make a.txt say 42", f'"{sys.executable}" "{script}"')
    (out,) = env.run({"x": env.host("x", GOOD)}, [task], attempts=2)
    assert out.status == "failed"
    assert "protected files changed while the check was running: tests/test_x.py" in (
        env.prompts("x")[1]
    )
    assert (env.work / "tests" / "test_x.py").read_text() == "# original\n"


def install_hook(env, body):
    hook = env.work / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\n" + body + "\n", newline="\n")
    hook.chmod(0o755)


def test_commit_hook_that_changes_files_is_rechecked(env):
    install_hook(env, "printf ' hooked' >> a.txt\ngit add a.txt")
    (out,) = env.run({"x": env.host("x", GOOD)})
    assert out.status == "passed"
    assert git(env.work, "show", "HEAD:a.txt") == "42 hooked"
    assert env.events("task_passed")[0]["tree"] == git(env.work, "rev-parse", "HEAD^{tree}")


def test_commit_hook_that_breaks_the_checks_fails_the_task(env):
    install_hook(env, "printf bad > a.txt\ngit add a.txt")
    start = git(env.work, "rev-parse", "main")
    (out,) = env.run({"x": env.host("x", GOOD)})
    assert out.status == "failed" and "commit hooks changed the files" in out.reason
    assert git(env.work, "rev-parse", "HEAD") == start and (env.work / "a.txt").read_text() == "0"


def test_sensitive_note_follows_the_reviewed_tree(env):
    hosts = {"x": env.host("x", "write(want)\nif n > 1: write('[x]', 'pyproject.toml')"),
             "r": env.host("r", REVIEW)}  # fmt: skip
    (out,) = env.run(hosts, review="r")
    assert "review by hand: changed pyproject.toml" in out.reason


def test_resume_hash_covers_all_checks(env):
    hosts = {"x": env.host("x", GOOD)}
    env.run(hosts)
    ok = f'"{sys.executable}" -c "pass"'
    (out,) = env.run(hosts, checks={"extra": ok})
    assert out.attempts == 1 and len(env.prompts("x")) == 2  # ran again, not skipped


# ---------------------------------------------------------------- race clones

def test_racer_cannot_reach_the_main_repo(env):
    code = (
        "import subprocess\n"
        "cmd = ['git', 'rev-parse', '--git-common-dir']\n"
        "common = subprocess.check_output(cmd).decode().strip()\n"
        "pathlib.Path(common).resolve().parent.joinpath('a.txt').write_text('HACK')\n"
        "write(want)"
    )
    hosts = {"a": env.host("a", code), "b": env.host("b", code)}
    out = race(env.work, env.config(hosts), env.ledger, env.task(), env.said.append)
    assert out.status == "passed" and "not checked out" not in out.reason
    assert (env.work / "a.txt").read_text() == "42"
    assert git(env.work, "branch", "--show-current").startswith("greenlatch/t1-race-")
    assert git(env.work, "remote") == ""


def test_race_leaves_branch_unchecked_when_main_folder_changed(env):
    intruder = env.work / "intruder.txt"
    hosts = {"a": env.host("a", f"write(want)\npathlib.Path(r'{intruder}').write_text('x')"),
             "b": env.host("b", GOOD)}  # fmt: skip
    out = race(env.work, env.config(hosts), env.ledger, env.task(), env.said.append)
    assert out.status == "passed" and "not checked out" in out.reason
    assert "intruder.txt" in out.reason
    assert git(env.work, "branch", "--show-current") == "main"
    assert git(env.work, "branch", "--list", "greenlatch/t1-race-*")


def test_race_cleanup_never_hides_the_real_outcome(env, monkeypatch):
    from greenlatch import loop

    hosts = {"a": env.host("a", GOOD), "b": env.host("b", GOOD)}

    def in_use(path, **kw):
        raise PermissionError("in use")

    with monkeypatch.context() as m:  # a locked file: the win still counts
        m.setattr(loop.shutil, "rmtree", in_use)
        out = race(env.work, env.config(hosts), env.ledger, env.task(), env.said.append)
    assert out.status == "passed" and any("could not delete" in line for line in env.said)

    def broken(root, dest, base):
        raise LoopError("clone failed")

    git(env.work, "switch", "-q", "main")
    monkeypatch.setattr(loop, "_clone", broken)  # nothing was created: the clone error surfaces
    with pytest.raises(LoopError, match="clone failed"):
        race(env.work, env.config(hosts), env.ledger, env.task(), env.said.append)


def test_refuses_to_start_below_the_top_folder(env):
    sub = env.work / "app"
    sub.mkdir()
    config = env.config({"a": env.host("a", GOOD), "b": env.host("b", GOOD)})
    for start in (lambda: run(sub, config, env.ledger, [env.task()]),
                  lambda: race(sub, config, env.ledger, env.task())):  # fmt: skip
        with pytest.raises(LoopError, match="top folder"):
            start()


def test_race_counts_deleted_and_binary_lines(env):
    def commit(name, body):
        (env.work / name).write_bytes(body)
        git(env.work, "add", "-A")
        git(env.work, "commit", "-qm", name)
        return git(env.work, "rev-parse", "HEAD")

    base = commit("big.txt", b"x\n" * 200)
    cut = commit("big.txt", b"y\n")
    binary = commit("img.bin", bytes(range(256)) * 4)
    assert _lines(env.work, base, cut) == 201
    assert _lines(env.work, cut, binary) > 1000


def test_checkout_of_another_branch_is_undone_and_reported(env):
    git(env.work, "checkout", "-q", "-b", "feature")
    (env.work / "wip.py").write_text("x = 1\n")
    git(env.work, "add", "-A")
    git(env.work, "commit", "-qm", "wip")
    git(env.work, "checkout", "-q", "main")
    code = ("import subprocess\n"
            "subprocess.run(['git', 'checkout', '-q', 'feature'], check=True)\nwrite(want)")
    (out,) = env.run({"x": env.host("x", code)})
    assert "switched to refs/heads/feature" in out.reason
