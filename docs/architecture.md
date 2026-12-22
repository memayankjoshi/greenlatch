# Architecture

greenlatch does not replace your coding agent. The agent CLI ("host") keeps its own model loop, tools and
sandbox. greenlatch adds the parts a model should not be trusted to do for itself: deciding when work is
done, enforcing limits, and keeping the record.

```
                 greenlatch run / race / research      (outer loop, separate process)
                        |            ^
         prompt, limits |            | result, usage
                        v            |
        claude | codex | agy | opencode | any command  (host: model loop, tools, sandbox)
                        |            ^
             hooks, MCP |            | deny / block / clipped output
                        v            |
              policy   gate   anchors   ledger         (shared code, one behaviour per host)
```

Python 3.11+, standard library only.

## Modules

Imports point down this list. The one exception: `hosts.py` asks `install.py` for the OpenCode plugin.

| Module | Job |
|---|---|
| `cli.py` | Argument parsing and printing |
| `install.py` | Write and remove host configuration |
| `loop.py`, `research.py` | The two outer loops |
| `mcp.py`, `hook.py` | Entry points that hosts call |
| `hosts.py` | One adapter per CLI: build the command, parse the result |
| `gate.py` | Load `greenlatch.toml`, run checks, guard protected files |
| `policy.py`, `anchors.py` | Allow/deny decisions; hash-anchored read and edit |
| `quota.py` | Last usage each host reported, kept in `~/.greenlatch/quota.json` |
| `ledger.py` | Event log, blob store, output clipping |

## Contracts

### ledger.py
`Ledger(workspace)`: `append(type, **data)`, `events(type=None)`, `verify() -> line | None`,
`put(text) -> blob`, `get(blob)`, `clip(text)`.

### policy.py
```python
decide(kind: str, value: str, root: Path, rules: Rules = Rules()) -> str | None
```
`kind` is `"shell"`, `"read"` or `"write"`; `value` is a command line or a path. Returns the reason
for a denial, or `None` to allow. `Rules(allow, deny, frozen)` holds user regexes for commands and
globs for frozen paths. Every reason says what to do instead.

### anchors.py
```python
render(text, start=1, limit=None) -> str        # "12:a3f|code"
apply(text, edits: list[dict]) -> str           # raises StaleAnchor or BadEdit
```
An edit is `{"op": "replace" | "insert_after" | "delete", "at": "12:a3f", "to": "15:0bc", "text": "..."}`.
All edits in one call apply atomically or not at all.

### gate.py
```python
load(root) -> Config                            # greenlatch.toml, validated
run_checks(root, checks, ledger, minutes) -> CheckResult(ok, name, command, code, output, signature, seconds)
Guard(root, globs, thaw, checks).restore() -> list[str]   # puts frozen files back, returns them
```

### hosts.py
```python
get(spec: str, config: Config) -> Host          # "claude", "codex:gpt-6.1-sol", "opencode:x/y"
host.run(prompt, cwd, mode="edit" | "read" | "web", session, seconds, silence, usd) -> Result
Result(text, session, usage, usd, error, seconds, quota)
```
`usd` is `None` when the host does not report a cost. It is never guessed.

### quota.py
`load()`, `save(host, reading)`, `used_up_until(host) -> timestamp | None`. `Host.run` saves what a
host reports and refuses to start a host that is used up, so every caller moves on the same way.

## Rules the code enforces

1. **Default fail.** A task passes only when its check command exits 0 in greenlatch's own process. What the
   agent says about its work is never used as evidence.
2. **Frozen tests.** Existing test files are snapshotted before the agent starts and restored before
   checks run. New test files are allowed; new test-runner config is not.
3. **An honest way out.** An agent can end with `GREENLATCH: BLOCKED <reason>`. The task is then reported as
   blocked, never as passed.
4. **Raw feedback.** A retry gets the check output itself, not a model's summary of it.
5. **No progress, no retry.** The same failure with the same diff twice moves on to the next host.
6. **Limits live outside the model.** Attempts, wall clock, silence and cost.
7. **One writer.** Parallel attempts (`greenlatch race`) each get their own clone.
8. **Review is advisory.** A reviewer is a fresh session that sees the goal, the diff and which checks passed. It
   can request one fix round. It cannot turn a failing check into a pass.
9. **Quotes are checked by code.** In research mode greenlatch downloads each source itself and drops any
   claim whose quote is not in it.
10. **One policy.** The same `decide()` answers host hooks and greenlatch's own MCP tools.

## What this is not

The policy is a guardrail, not a sandbox: a program the agent writes can still do what the policy
would refuse as a command. Use the host's own sandbox or a container for untrusted code. The ledger
chain shows accidental or partial edits; someone who can rewrite the whole file can also rebuild it.
