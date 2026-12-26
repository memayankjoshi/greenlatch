# ruff: noqa: E501
import io
import json
import shutil
import subprocess

import pytest

from greenlatch.hook import main

HOSTS = ("claude", "codex", "agy", "opencode")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("GREENLATCH_MODE", raising=False)


@pytest.fixture
def proj(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def call(host, payload, raw=None):
    out, err = io.StringIO(), io.StringIO()
    code = main(host, io.StringIO(raw if raw is not None else json.dumps(payload)), out, err)
    text = out.getvalue().strip()
    return code, (json.loads(text) if text else None), err.getvalue()


def pre(host, tool, args, cwd, event="PreToolUse"):
    if host == "agy":
        return {"hookEventName": event, "cwd": str(cwd), "conversationId": "c1",
                "toolCall": {"name": tool, "args": args}}  # fmt: skip
    if host == "opencode":
        return {
            "event": "execute.before",
            "tool": tool,
            "input": args,
            "cwd": str(cwd),
            "session": "s",
        }
    return {
        "hook_event_name": event,
        "tool_name": tool,
        "tool_input": args,
        "cwd": str(cwd),
        "session_id": "s1",
    }


def push(host, cwd):
    tool, args = {"claude": ("Bash", {"command": "git push --force origin main"}),
                  "codex": ("Bash", {"command": "git push --force origin main"}),
                  "agy": ("run_command", {"CommandLine": "git push --force origin main"}),
                  "opencode": ("shell", {"command": "git push --force origin main"})}[host]  # fmt: skip
    return pre(host, tool, args, cwd)


def ok_call(host, cwd):
    tool, args = {"claude": ("PowerShell", {"command": "git status"}), "codex": ("Bash", {"command": "ls"}),
                  "agy": ("run_command", {"CommandLine": "git status"}),
                  "opencode": ("shell", {"command": "git status"})}[host]  # fmt: skip
    return pre(host, tool, args, cwd)


@pytest.mark.parametrize("host", HOSTS)
def test_deny_format(host, proj):
    code, out, _ = call(host, push(host, proj))
    assert code == 0
    if host in ("claude", "codex"):
        spec = out["hookSpecificOutput"]
        assert spec["hookEventName"] == "PreToolUse" and spec["permissionDecision"] == "deny"
        reason = spec["permissionDecisionReason"]
    else:
        assert out["decision"] == "deny"
        reason = out["reason"]
    assert reason


@pytest.mark.parametrize("host", HOSTS)
def test_allow_prints_nothing_interactive(host, proj):
    code, out, _ = call(host, ok_call(host, proj))
    assert code == 0
    assert out == ({} if host in ("agy", "opencode") else None)


def test_edit_mode_agy_approves_and_uses_loop_rules(proj, monkeypatch):
    monkeypatch.setenv("GREENLATCH_MODE", "edit")
    (proj / "greenlatch.toml").write_text('[policy]\nfrozen = ["secret_spec.md"]\n')
    (proj / "secret_spec.md").write_text("x")
    assert call("agy", ok_call("agy", proj))[1] == {"decision": "auto_approve"}
    assert call("claude", ok_call("claude", proj))[1] is None
    edit = pre("claude", "Edit", {"file_path": "secret_spec.md"}, proj)
    assert call("claude", edit)[1] is None  # frozen belongs to the loop's guard in edit mode
    monkeypatch.delenv("GREENLATCH_MODE")
    assert call("claude", edit)[1]["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("mode", ["read", "web"])
def test_read_mode_denies_shell_and_writes(mode, proj, monkeypatch):
    monkeypatch.setenv("GREENLATCH_MODE", mode)
    (proj / "a.txt").write_text("x")
    for tool, args in (("Bash", {"command": "ls"}), ("Write", {"file_path": "n.txt"}),
                       ("Edit", {"file_path": "a.txt"})):  # fmt: skip
        out = call("claude", pre("claude", tool, args, proj))[1]
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert call("claude", pre("claude", "Read", {"file_path": "a.txt"}, proj))[1] is None
    assert call("claude", pre("claude", "WebFetch", {"url": "http://x"}, proj))[1] is None


def test_apply_patch_paths_are_checked(proj):
    patch = "*** Begin Patch\n*** Add File: ok.txt\n+hi\n*** Update File: .env\n@@\n-a\n+b\n*** End Patch"
    out = call("codex", pre("codex", "apply_patch", {"command": patch}, proj))[1]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    patch = "*** Begin Patch\n*** Add File: ok.txt\n+hi\n*** End Patch"
    assert call("codex", pre("codex", "apply_patch", {"command": patch}, proj))[1] is None


def test_greenlatch_tools_allowed_unknown_tools_checked(proj):
    assert (
        call("claude", pre("claude", "mcp__greenlatch__run", {"command": "git push --force"}, proj))[1]
        is None
    )
    out = call("claude", pre("claude", "mcp__other__thing", {"command": "git push --force"}, proj))[
        1
    ]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    out = call("claude", pre("claude", "Mystery", {"path": ".env"}, proj))[1]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert call("claude", pre("claude", "Mystery", {"nothing": 1}, proj))[1] is None


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("raw", ["", "not json", "[1]", "null"])
def test_garbage_fails_closed(host, raw):
    code, out, _ = call(host, None, raw=raw)
    assert code == 0
    text = json.dumps(out)
    assert "deny" in text and "could not read" in text


@pytest.mark.parametrize("host", HOSTS)
def test_invalid_toml_fails_closed(host, proj):
    (proj / "greenlatch.toml").write_text("[checks\n")
    out = call(host, ok_call(host, proj))[1]
    assert "greenlatch.toml" in json.dumps(out) and "deny" in json.dumps(out)


# ---------------------------------------------------------------- stop

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                   capture_output=True)  # fmt: skip


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("1")
    (tmp_path / "greenlatch.toml").write_text('[checks]\nt = "exit 1"\n')
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "i")
    return tmp_path


def stop(host, root, session="s1"):
    if host == "agy":
        return call(host, {"hookEventName": "Stop", "cwd": str(root), "conversationId": session})
    return call(host, {"hook_event_name": "Stop", "cwd": str(root), "session_id": session})


def events(root, kind):
    from greenlatch.ledger import Ledger

    return list(Ledger(root).events(kind))


@needs_git
def test_stop_clean_tree_question_session_not_blocked(repo):
    assert stop("claude", repo) == (0, {}, "")  # no state: records HEAD and passes
    assert json.loads((repo / ".greenlatch/stop-state.json").read_text())["head"]
    assert stop("claude", repo) == (0, {}, "")
    assert not events(repo, "stop_check")


@needs_git
def test_stop_after_commit_is_held_to_checks(repo):
    call("claude", pre("claude", "Bash", {"command": "ls"}, repo))  # first call records HEAD
    (repo / "a.txt").write_text("2")
    git(repo, "commit", "-qam", "work")
    code, out, _ = stop("claude", repo)
    assert out["decision"] == "block"
    assert stop("claude", repo)[1]["decision"] == "block"  # still not trusted: head not moved


@needs_git
def test_stop_blocks_then_gives_up_after_three(repo):
    (repo / "a.txt").write_text("2")
    for _ in range(2):
        code, out, _ = stop("claude", repo)
        assert code == 0 and out["decision"] == "block" and "failed" in out["reason"]
    code, out, err = stop("claude", repo)
    assert out == {} and "still fails" in err
    assert len(events(repo, "stop_check")) == 3
    _, out, _ = stop("agy", repo, session="other")
    assert out["decision"] == "continue"


@needs_git
def test_stop_passing_state_is_remembered(repo):
    (repo / "greenlatch.toml").write_text('[checks]\nt = "exit 0"\n')
    (repo / "new.txt").write_text("n")
    assert stop("codex", repo)[1] == {}
    assert stop("codex", repo)[1] == {}
    assert len(events(repo, "stop_check")) == 1
    (repo / "new.txt").write_text("changed")
    stop("codex", repo)
    assert len(events(repo, "stop_check")) == 2


@needs_git
def test_stop_does_nothing_in_loop_mode_or_without_checks(repo, monkeypatch):
    (repo / "a.txt").write_text("2")
    monkeypatch.setenv("GREENLATCH_MODE", "edit")
    assert stop("claude", repo)[1] == {}
    monkeypatch.delenv("GREENLATCH_MODE")
    (repo / "greenlatch.toml").write_text("# nothing\n")
    assert stop("claude", repo)[1] == {}


def test_stop_error_never_traps_the_user(proj):
    (proj / "greenlatch.toml").write_text("[checks\n")
    code, out, err = stop("claude", proj)
    assert (code, out) == (0, {}) and "stop check skipped" in err


def test_stop_lets_an_agent_hand_back_to_the_user(proj):
    (proj / "greenlatch.toml").write_text("[checks]\nbad = \"python -c 'raise SystemExit(1)'\"\n")
    (proj / "new.txt").write_text("x")
    base = {"hook_event_name": "Stop", "cwd": str(proj), "session_id": "s9"}
    assert call("claude", base)[1]["decision"] == "block"
    asked = {**base, "last_assistant_message": "Which one?\n\nGREENLATCH: BLOCKED need a decision"}
    assert call("claude", asked)[1] == {}


def test_stop_is_not_released_by_only_mentioning_the_phrase(proj):
    (proj / "greenlatch.toml").write_text("[checks]\nbad = \"python -c 'raise SystemExit(1)'\"\n")
    (proj / "new.txt").write_text("x")
    for i, said in enumerate((
        "Done.\n\nGREENLATCH: BLOCKED is not applicable here; the goal was achievable.",
        "I did not need to say GREENLATCH: BLOCKED for this.",
        "GREENLATCH: BLOCKED <reason>",
        "Updated a.txt.\n\nGreenlatch blocked `git stash`, so I edited the file directly.",
    )):  # fmt: skip
        out = call("claude", {"hook_event_name": "Stop", "cwd": str(proj), "session_id": f"m{i}",
                              "last_assistant_message": said})[1]  # fmt: skip
        assert out.get("decision") == "block", said


def test_stop_lets_go_when_steps_follow_the_blocked_line(proj):
    (proj / "greenlatch.toml").write_text("[checks]\nbad = \"python -c 'raise SystemExit(1)'\"\n")
    (proj / "new.txt").write_text("x")
    said = ("I need you.\nGREENLATCH: BLOCKED the tests need a running Postgres\nTo unblock me:\n"
            "1. a\n2. b\n3. c\n4. d\nThen ask again.")
    assert call("claude", {"hook_event_name": "Stop", "cwd": str(proj), "session_id": "k1",
                           "last_assistant_message": said})[1] == {}  # fmt: skip


def test_stop_holds_again_after_giving_up(proj):
    (proj / "greenlatch.toml").write_text("[checks]\nbad = \"python -c 'raise SystemExit(1)'\"\n")
    (proj / "new.txt").write_text("x")
    base = {"hook_event_name": "Stop", "cwd": str(proj), "session_id": "s8"}
    kinds = [bool(call("claude", base)[1]) for _ in range(4)]
    assert kinds == [True, True, False, True]


def test_list_commands_are_checked_and_odd_commands_denied(proj):
    deny = lambda out: out["hookSpecificOutput"]["permissionDecision"] == "deny"  # noqa: E731
    argv = ["git", "push", "--force", "origin", "main"]
    assert deny(call("claude", pre("claude", "shell", {"command": argv}, proj))[1])
    assert deny(call("claude", pre("claude", "shell", {"command": {"a": 1}}, proj))[1])
    assert deny(call("codex", pre("codex", "apply_patch", {"command": 5}, proj))[1])
    assert call("claude", pre("claude", "shell", {"command": ["ls", "-l"]}, proj))[1] is None


def test_agy_read_tools(proj):
    out = call("agy", pre("agy", "view_file", {"AbsolutePath": str(proj / "x.txt")}, proj))[1]
    assert out == {}
    out = call("agy", pre("agy", "view_file", {"AbsolutePath": str(proj / ".env")}, proj))[1]
    assert out["decision"] == "deny"
    assert call("agy", pre("agy", "grep_search", {"SearchPath": str(proj)}, proj))[1] == {}


@pytest.fixture
def two(tmp_path):
    """A real repository with two commits, a.txt and b.txt tracked, and a branch `other`."""
    git(tmp_path, "init", "-q")
    for n in (1, 2):
        (tmp_path / "a.txt").write_text(str(n))
        (tmp_path / "b.txt").write_text(str(n))
        git(tmp_path, "add", ".")
        git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", str(n))
    git(tmp_path, "branch", "other")
    return tmp_path


@pytest.mark.parametrize(
    "cmd",
    ["git stash", "git stash pop", "git -C x stash drop", "git push", "git config user.name x",
     "git switch main", "git checkout -b new", "git checkout feature", "git checkout -f feature",
     "git checkout nothere.txt", "git checkout -", "git worktree add ../w", "cd a && git stash",
     "git checkout other --", "git checkout other -- ", "git checkout other", "git checkout -B n",
     "git -C . checkout -", "git -c core.x=1 checkout -b n", "git checkout --orphan n",
     "git checkout --detach", "git checkout --track origin/x", "git checkout HEAD",
     "git checkout other -- ; git status"],
)  # fmt: skip
def test_edit_mode_blocks_git_state_the_loop_owns(cmd, two, monkeypatch):
    monkeypatch.setenv("GREENLATCH_MODE", "edit")
    out = call("claude", pre("claude", "Bash", {"command": cmd}, two))[1]
    assert "greenlatch manages branches" in out["hookSpecificOutput"]["permissionDecisionReason"]
    monkeypatch.delenv("GREENLATCH_MODE")
    reason = call("claude", pre("claude", "Bash", {"command": cmd}, two))[1]
    assert not reason or "greenlatch manages" not in json.dumps(reason)


@pytest.mark.parametrize(
    "cmd",
    ["git stash list", "git stash show -p", "git config --get user.name", "git status",
     "git checkout -- a.txt", "git checkout a.txt", "git checkout HEAD~1 -- a.txt",
     "git checkout HEAD -- a.txt", "git checkout HEAD a.txt", "git checkout gone.txt",
     "git checkout HEAD gone.txt", "git checkout '*.txt'", "git checkout HEAD~1 -- gone.txt",
     "git -C . checkout gone.txt", "git commit -m 'stash the thing'"],
)  # fmt: skip
def test_edit_mode_allows_read_only_git(cmd, two, monkeypatch):
    (two / "gone.txt").write_text("x")
    git(two, "add", "gone.txt")
    git(two, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "g")
    (two / "gone.txt").unlink()
    monkeypatch.setenv("GREENLATCH_MODE", "edit")
    assert call("claude", pre("claude", "Bash", {"command": cmd}, two))[1] is None


def test_checkout_is_refused_when_git_cannot_answer(proj, monkeypatch):
    (proj / "a.txt").write_text("x")  # `.git` is an empty directory: git cannot answer
    monkeypatch.setenv("GREENLATCH_MODE", "edit")
    out = call("claude", pre("claude", "Bash", {"command": "git checkout a.txt"}, proj))[1]
    assert "greenlatch manages branches" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("event", ["PreToolUse", "Stop"])
def test_hook_decides_while_the_ledger_is_locked(host, event, repo, monkeypatch):
    import time

    from greenlatch import ledger as ledger_module

    if host == "opencode" and event == "Stop":
        pytest.skip("opencode reports idle, not Stop")

    def stuck(self):
        raise OSError("lock held")

    waits = []
    real = ledger_module.Ledger.__init__

    def init(self, workspace, wait=120):
        waits.append(wait)
        real(self, workspace, wait)

    monkeypatch.setattr(ledger_module.Ledger, "_lock", stuck)
    monkeypatch.setattr(ledger_module.Ledger, "__init__", init)
    start = time.monotonic()
    if event == "Stop":
        (repo / "a.txt").write_text("changed")
        monkeypatch.setattr("greenlatch.gate.run_checks", lambda *a, **k: _failed())
        code, out, _ = stop(host, repo)
        assert out and "greenlatch check" in json.dumps(out)
    else:
        code, out, _ = call(host, push(host, repo))
        assert "deny" in json.dumps(out)
    assert code == 0 and time.monotonic() - start < 5
    assert waits and max(waits) <= 5  # hooks wait at most 5 s for the lock


def _failed():
    from greenlatch.gate import CheckResult

    return CheckResult(False, "t", "exit 1", 1, "boom", "sig", 0.0)


def test_unknown_tools_have_both_path_and_command_checked():
    from greenlatch.hook import _items

    assert _items("exec_command", {"cmd": ["bash", "-lc", "rm -rf ~"]}) == [
        ("shell", "bash -lc 'rm -rf ~'")
    ]
    assert _items("other", {"path": "a.py", "command": "rm -rf ~"}) == [
        ("write", "a.py"),
        ("shell", "rm -rf ~"),
    ]
    assert _items("Edit", {"file_path": "a.py", "command": "create"}) == [("write", "a.py")]
