# ruff: noqa: E501
import json
import shlex
import shutil
import subprocess
import sys
import tomllib

import pytest

from greenlatch import install
from greenlatch.install import init, opencode_plugin_dir, remove

HOSTS = ["claude", "codex", "agy", "opencode"]


@pytest.fixture(autouse=True)
def _no_greenlatch_on_path(monkeypatch):
    real = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda n, *a, **k: None if n == "greenlatch" else real(n, *a, **k)
    )


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_init_twice_changes_nothing(tmp_path):
    init(tmp_path, HOSTS)
    first = snapshot(tmp_path)
    again = init(tmp_path, HOSTS)
    assert snapshot(tmp_path) == first
    assert all(line.startswith(("unchanged", "hook command")) for line in again)
    assert not list(tmp_path.rglob("*.greenlatch-backup"))


def test_init_writes_expected_host_files(tmp_path):
    init(tmp_path, HOSTS)
    s = json.loads((tmp_path / ".claude/settings.json").read_text())
    hook = s["hooks"]["PreToolUse"][0]["hooks"][0]
    assert s["hooks"]["PreToolUse"][0]["matcher"] == "*" and hook["args"][-2:] == ["hook", "claude"]
    assert "Stop" in s["hooks"]
    assert (
        json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["greenlatch"]["args"][-1] == "mcp"
    )
    codex = json.loads((tmp_path / ".codex/hooks.json").read_text())["hooks"]["PreToolUse"][0][
        "hooks"
    ][0]
    assert "hook codex" in codex["command"] and "hook codex" in codex["commandWindows"]
    agy = json.loads((tmp_path / ".agents/hooks.json").read_text())["greenlatch"]
    assert agy["Stop"][0]["timeout"] == 900 and agy["PreToolUse"][0]["matcher"] == ".*"
    assert "mcp_servers.greenlatch" in (tmp_path / ".codex/config.toml").read_text()
    tomllib.loads((tmp_path / ".codex/config.toml").read_text())
    oc = json.loads((tmp_path / "opencode.json").read_text())
    assert oc["mcp"]["servers"]["greenlatch"]["type"] == "local"
    plugin = (tmp_path / ".opencode/plugins/greenlatch.js").read_text()
    assert "__GREENLATCH_COMMAND__" not in plugin
    assert (tmp_path / ".agents/skills/greenlatch/SKILL.md").exists()
    assert (tmp_path / ".claude/skills/greenlatch/SKILL.md").exists()
    agents = (tmp_path / "AGENTS.md").read_text()
    assert agents.count("greenlatch:start") == 1 and len(agents.splitlines()) <= 8


def test_init_then_remove_restores_originals(tmp_path):
    settings = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}],
                                       "Notification": []}, "zlast": 1, "alast": 2}  # fmt: skip
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text(json.dumps(settings, indent=2))
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    (tmp_path / "AGENTS.md").write_bytes(b"# mine\nno trailing newline")
    (tmp_path / "CLAUDE.md").write_bytes(b"claude notes\n")
    (tmp_path / "opencode.json").write_text('{"theme": "dark"}')
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_bytes(b'model = "x"\n')
    before = snapshot(tmp_path)
    init(tmp_path, HOSTS)
    assert "greenlatch" in (tmp_path / "CLAUDE.md").read_text()
    s = json.loads((tmp_path / ".claude/settings.json").read_text())
    assert list(s) == ["model", "hooks", "zlast", "alast"]  # order kept
    assert s["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "mine"
    remove(tmp_path, HOSTS)
    after = snapshot(tmp_path)
    (tmp_path / "greenlatch.toml").unlink()
    after.pop("greenlatch.toml")
    for name, data in before.items():
        if name.endswith(".json"):
            assert json.loads(after[name]) == json.loads(data), name
        else:
            assert after[name] == data, name
    assert set(after) == set(before)


def test_remove_on_fresh_dir_leaves_only_greenlatch_toml(tmp_path):
    init(tmp_path, HOSTS)
    lines = remove(tmp_path, HOSTS)
    assert snapshot(tmp_path).keys() == {"greenlatch.toml"}
    assert any("deleted" in line for line in lines)
    assert remove(tmp_path, HOSTS) == ["nothing to remove"]


def test_shared_skill_kept_while_another_host_uses_it(tmp_path):
    init(tmp_path, ["codex", "agy"])
    remove(tmp_path, ["codex"])
    assert (tmp_path / ".agents/skills/greenlatch/SKILL.md").exists()
    assert (tmp_path / "AGENTS.md").exists()
    remove(tmp_path, ["agy"])
    assert not (tmp_path / ".agents").exists()


def test_comments_or_bad_json_left_untouched(tmp_path):
    (tmp_path / "opencode.jsonc").write_text('{\n  // mine\n  "theme": "dark"\n}\n')
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text('{ // c\n "a": 1}')
    before = snapshot(tmp_path)
    lines = init(tmp_path, ["claude", "opencode"])
    after = snapshot(tmp_path)
    for name in before:
        assert after[name] == before[name]
    assert "opencode.jsonc" not in "".join(p for p in after if p.endswith(".greenlatch-backup"))
    assert sum("add by hand" in line for line in lines) == 2
    assert not (tmp_path / "opencode.json").exists()
    assert any('"greenlatch"' in line for line in lines)


def test_codex_toml_refuses_existing_server(tmp_path):
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text('[mcp_servers.greenlatch]\ncommand = "mine"\n')
    lines = init(tmp_path, ["codex"])
    assert (tmp_path / ".codex/config.toml").read_text() == '[mcp_servers.greenlatch]\ncommand = "mine"\n'
    assert any("already exists" in line for line in lines)


def test_paths_with_spaces_quote_correctly(tmp_path, monkeypatch):
    argv = ["C:\\Program Files\\Py thon\\python.exe", "-m", "greenlatch", "hook", "codex"]
    assert shlex.split(shlex.join(["/opt/my py/python", "-m", "greenlatch"])) == [
        "/opt/my py/python",
        "-m",
        "greenlatch",
    ]
    line = install._win(argv)
    assert line.startswith('""C:\\Program Files') and line.endswith(
        'hook codex"'
    )  # cmd /C strips one pair
    root = tmp_path / "my project"
    root.mkdir()
    init(root, ["claude", "agy"])
    agy = json.loads((root / ".agents/hooks.json").read_text())["greenlatch"]["Stop"][0]["command"]
    assert "greenlatch" in agy and "hook agy" in agy


def test_plain_greenlatch_command_when_on_path(tmp_path, monkeypatch):
    monkeypatch.setattr(
        shutil, "which", lambda n, *a, **k: "/usr/bin/greenlatch" if n == "greenlatch" else None
    )
    lines = init(tmp_path, ["claude"])
    hook = json.loads((tmp_path / ".claude/settings.json").read_text())["hooks"]["PreToolUse"][0][
        "hooks"
    ][0]
    assert hook["command"] == "greenlatch" and hook["args"] == ["hook", "claude"]
    assert "portable" in lines[0]


def test_starter_greenlatch_toml_guesses(tmp_path):
    def checks(files):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        for name, text in files.items():
            (d / name).write_text(text)
        init(d, ["claude"])
        return tomllib.loads((d / "greenlatch.toml").read_text()).get("checks", {})

    assert checks({"package.json": '{"scripts": {"test": "jest"}}'}) == {"test": "npm test"}
    assert (
        checks({"package.json": '{"scripts": {"test": "echo \\"no test specified\\" && exit 1"}}'})
        == {}
    )
    assert checks({"pyproject.toml": "[tool.pytest.ini_options]\n"}) == {
        "test": "python -m pytest -q"
    }
    assert checks({"go.mod": "module x"}) == {"test": "go test ./..."}
    assert checks({"Cargo.toml": "[package]"}) == {"test": "cargo test"}
    assert checks({"Makefile": "build:\n\tx\ntest:\n\ty\n"}) == {"test": "make test"}
    assert checks({"README.md": "x"}) == {}


def test_existing_greenlatch_toml_is_kept(tmp_path):
    (tmp_path / "greenlatch.toml").write_text("# mine\n")
    init(tmp_path, ["claude"])
    remove(tmp_path, ["claude"])
    assert (tmp_path / "greenlatch.toml").read_text() == "# mine\n"


def test_unknown_host(tmp_path):
    with pytest.raises(ValueError):
        init(tmp_path, ["vim"])


def test_opencode_plugin_dir(tmp_path):
    d = opencode_plugin_dir(tmp_path / "plug")
    assert json.loads((d / "package.json").read_text())["main"] == "index.js"
    assert "__GREENLATCH_COMMAND__" not in (d / "index.js").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_plugin_js_parses(tmp_path):
    init(tmp_path, ["opencode"])
    r = subprocess.run(
        ["node", "--check", str(tmp_path / ".opencode/plugins/greenlatch.js")],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr


def test_reinit_with_new_command_does_not_back_up_greenlatchs_own_files(tmp_path, monkeypatch):
    init(tmp_path, HOSTS)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "other python"))
    init(tmp_path, HOSTS)
    assert not list(tmp_path.rglob("*.greenlatch-backup"))
    assert "other python" in (tmp_path / ".opencode/plugins/greenlatch.js").read_text()
    remove(tmp_path, HOSTS)
    assert snapshot(tmp_path).keys() == {"greenlatch.toml"}


def test_remove_without_init_keeps_users_things(tmp_path):
    skill = tmp_path / ".claude/skills/greenlatch/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("my own skill")
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"greenlatch": {"command": "mine"}}}))
    (tmp_path / ".claude/settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": "./webhook", "args": ["claude-notify"]}]}]}}))  # fmt: skip
    before = snapshot(tmp_path)
    lines = remove(tmp_path, ["claude"])
    assert snapshot(tmp_path) == before
    assert any("kept" in line for line in lines)
    assert "different" in "".join(init(tmp_path, ["claude"]))  # and init will not overwrite it
    assert json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["greenlatch"] == {
        "command": "mine"
    }


def test_edited_skill_is_kept_on_remove(tmp_path):
    init(tmp_path, ["claude"])
    skill = tmp_path / ".claude/skills/greenlatch/SKILL.md"
    skill.write_text(skill.read_text() + "\nmy note\n")
    assert any("kept" in line for line in remove(tmp_path, ["claude"]))
    assert skill.exists()


def test_user_hook_in_same_group_survives(tmp_path):
    (tmp_path / ".claude").mkdir()
    mine = {"type": "command", "command": "./webhook", "args": ["claude"]}
    settings = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [mine]}]}}
    (tmp_path / ".claude/settings.json").write_text(json.dumps(settings))
    init(tmp_path, ["claude"])
    s = json.loads((tmp_path / ".claude/settings.json").read_text())
    assert (
        s["hooks"]["PreToolUse"][0] == settings["hooks"]["PreToolUse"][0]
        and len(s["hooks"]["PreToolUse"]) == 2
    )
    remove(tmp_path, ["claude"])
    assert json.loads((tmp_path / ".claude/settings.json").read_text()) == settings


@pytest.mark.parametrize(
    "hooks", [{"PreToolUse": None}, {"PreToolUse": {}}, {"PreToolUse": [{}]}, [], 5]
)
def test_odd_hook_shapes_do_not_crash(tmp_path, hooks):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text(json.dumps({"hooks": hooks}))
    before = (tmp_path / ".claude/settings.json").read_bytes()
    init(tmp_path, ["claude"])
    remove(tmp_path, ["claude"])
    if not isinstance(hooks, dict) or hooks.get("PreToolUse") in (None, {}):
        assert (tmp_path / ".claude/settings.json").read_bytes() == before


def test_utf16_agents_md_is_left_alone(tmp_path):
    (tmp_path / "AGENTS.md").write_bytes("# hi".encode("utf-16"))
    before = snapshot(tmp_path)
    lines = init(tmp_path, ["claude"])
    assert (tmp_path / "AGENTS.md").read_bytes() == before["AGENTS.md"]
    assert any(line.startswith("skipped AGENTS.md") for line in lines)
    assert (tmp_path / ".claude/settings.json").exists()


def test_json_restored_byte_for_byte(tmp_path):
    raw = b'{"mcpServers":   {"other": {"command": "x"}}}'
    (tmp_path / ".mcp.json").write_bytes(raw)
    init(tmp_path, ["claude"])
    remove(tmp_path, ["claude"])
    assert (tmp_path / ".mcp.json").read_bytes() == raw
    assert not (tmp_path / ".mcp.json.greenlatch-backup").exists()


def test_crlf_markdown(tmp_path):
    raw = b"# mine\r\nline\r\n"
    (tmp_path / "AGENTS.md").write_bytes(raw)
    init(tmp_path, ["codex"])
    first = (tmp_path / "AGENTS.md").read_bytes()
    assert b"\n" not in first.replace(b"\r\n", b"")
    init(tmp_path, ["codex"])
    assert (tmp_path / "AGENTS.md").read_bytes() == first
    remove(tmp_path, ["codex"])
    assert (tmp_path / "AGENTS.md").read_bytes() == raw


def test_symlinked_config_is_written_through(tmp_path):
    real = tmp_path / "real.json"
    real.write_text("{}")
    link = tmp_path / ".mcp.json"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks not permitted")
    init(tmp_path, ["claude"])
    assert link.is_symlink() and "greenlatch" in real.read_text()
    remove(tmp_path, ["claude"])
    assert link.is_symlink() and json.loads(real.read_text()) == {}


def test_windows_line_endings_do_not_hide_greenlatchs_own_files(tmp_path):
    init(tmp_path, ["claude"])
    skill = tmp_path / ".claude/skills/greenlatch/SKILL.md"
    skill.write_bytes(skill.read_bytes().replace(b"\n", b"\r\n"))
    remove(tmp_path, ["claude"])
    assert not skill.exists()


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
@pytest.mark.parametrize("where", ["start", "middle", "end"])
def test_remove_never_joins_the_users_lines(tmp_path, nl, where):
    init(tmp_path, ["codex"])
    path = tmp_path / "AGENTS.md"
    block = path.read_bytes().decode().replace("\r\n", "\n").replace("\n", nl)
    above, below = f"# My rules{nl}", f"Use tabs.{nl}"
    text = {"start": block + below, "middle": above + block + below, "end": above + block}[where]
    path.write_bytes(text.encode())
    remove(tmp_path, ["codex"])
    left = path.read_bytes().decode()
    lines = [line for line in left.replace("\r\n", "\n").split("\n") if line]
    assert lines == {"start": ["Use tabs."], "middle": ["# My rules", "Use tabs."], "end": ["# My rules"]}[where]
    assert left.count("\n") == left.count(nl)  # the line endings stayed as they were


@pytest.mark.parametrize("where", ["start", "middle", "end"])
def test_remove_keeps_toml_valid(tmp_path, where):
    init(tmp_path, ["codex"])
    path = tmp_path / ".codex" / "config.toml"
    block = path.read_text(encoding="utf-8")
    above, below = 'model = "o3"\n', '[profiles.x]\nmodel = "y"\n'
    path.write_text({"start": block + below, "middle": above + block + below, "end": above + block}[where], encoding="utf-8")
    remove(tmp_path, ["codex"])
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "greenlatch" not in json.dumps(data)
    assert ("model" in data) == (where != "start") and ("profiles" in data) == (where != "end")
