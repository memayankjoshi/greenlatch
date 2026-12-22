# keel

One harness for every coding agent. keel drives Claude Code, Codex, Antigravity (`agy`), OpenCode or any other command-line agent, and counts a task as failed until your own checks pass.

Coding agents are good at writing code and poor at judging when they are done. keel takes that decision away from them: it runs the checks in its own process, protects the tests, enforces the limits and keeps the record. The agent keeps its own model, tools and login.

```
you ──> keel run ──> claude │ codex │ agy │ opencode │ any command
            │                    │
            │   <── changes ─────┘
            ├─ put frozen tests back
            ├─ run your checks ──> fail: raw output goes back, or the next agent takes over
            └─ pass ──> review by another agent (optional) ──> commit on a keel/ branch
```

Python 3.11+, no dependencies.

## Install

```bash
uv tool install git+https://github.com/memayankjoshi/keel
```

`pipx install git+https://github.com/memayankjoshi/keel` works too. You also need git and at least one agent CLI that is already logged in. `keel doctor` shows what it found.

## Use

**Work until the check passes.** Starts from a clean git tree, works on a new branch, never pushes.

```bash
keel run "Fix the timezone bug in the invoice export" --check "pytest tests/test_export.py -q"
```

**Start cheap, escalate when stuck.** Hosts are tried in order. The next one continues from the changes already made and gets the failing output.

```bash
keel run "Add rate limiting to login" --hosts claude:haiku,codex,claude:opus#high --review codex
```

**Race.** Each host works in its own clone of the repo. The smallest passing change wins. A clone has no ignored files such as `node_modules` or `.venv`, so the check has to install what it needs.

```bash
keel race "Make the parser handle nested quotes" --check "npm ci && npm test" --hosts claude,opencode
```

**Research with checked quotes.** keel downloads every cited page itself and drops claims whose quote is not on the page. What it could not check is listed in the report.

```bash
keel research "What changed in HTTP/3 prioritization since RFC 9218?" --tier 2
```

**Inside your normal agent sessions.** `keel init` connects the agents in a project, so you can keep working interactively:

```bash
keel init        # keel remove takes it out again; keel.toml and .keel/ stay
```

- Destructive commands and reads of credential files are refused, by the same rules in every agent.
- After changing something, the agent cannot finish its turn while the checks in `keel.toml` fail. keel lets go after the third failure in a row, or when the agent ends with `KEEL: BLOCKED <reason>` to ask you. This works in Claude Code and is built for Codex and agy. It does not work in one-shot `opencode run`, and is untested in interactive OpenCode.
- Six small tools over MCP: `read` and `edit` with line hashes, `run` with trimmed output, `blob` to look up the full output, `check`, and `consult` to ask a different agent.

Codex asks you to trust the hooks once, under `/hooks`.

## Configure

Everything is optional. `keel init` writes a starter `keel.toml`.

```toml
[checks]                      # run for every task, in order
test = "pytest -q"
lint = "ruff check ."

[limits]
attempts = 3                  # per host
minutes = 60                  # whole run
usd = 5.0                     # whole run, where the host reports cost

[hosts]
build = ["claude:sonnet", "codex"]   # name[:model][#effort], tried in order
review = "codex"

[policy]
allow = []                    # regexes for commands to let through
deny = ["terraform apply"]
frozen = ["schema/**"]        # tests are already protected during keel run

[host.mytool]                 # any other CLI; without {prompt} it gets the prompt on stdin
cmd = ["mytool", "--yes", "-p", "{prompt}"]

[[task]]                      # `keel run` without a goal works through these
id = "login-limit"
goal = "Limit login attempts to 5 per minute per IP"
check = "pytest tests/test_login.py -q"
thaw = ["tests/test_login.py"]       # tests this task may edit
```

An interrupted list of tasks continues where it stopped if you run it again from the keel branch.

`keel log` shows runs, tokens and cost per host. `keel log --last` shows the last prompt and answer in full.

## How it keeps agents honest

- Existing tests are copied into memory before the agent starts and put back before the checks run. So are files the check command names, and npm scripts. If changing one of them is the job, pass `--thaw <file>`.
- An agent can say `KEEL: BLOCKED <reason>`, and the task is reported as blocked. In published tests, giving agents a way out sharply reduced cheating for some models.
- The same failure with the same diff twice means no progress, and the next host takes over.
- A reviewer is a fresh, read-only session that sees the goal, the diff and the checks. Its opinion can trigger one more fix round. It cannot turn a failing check into a pass.

The papers behind these choices, including evidence against some of them, are in [docs/evidence.md](docs/evidence.md). The design is in [docs/architecture.md](docs/architecture.md).

## Limits

- **It is not a sandbox.** The policy stops common destructive commands, but a script the agent writes can still do anything your user can. Use the agent's own sandbox or a container for code you do not trust.
- **A pass is as good as your check.** Weak tests let weak work through. keel tells you when a check already passed before any work, or when files that can influence it were changed.
- **Codex and agy do not report cost**, so the `usd` limit cannot cover them. Time and attempt limits always apply.
- **Support differs by host.** Claude Code and OpenCode were tested with real runs on Windows. Codex was tested up to its login, and agy only against its documentation.
- In research mode, PDFs other than arXiv papers and pages that need JavaScript are reported as unchecked. Whether a real quote supports the sentence around it is still a model's judgement, and the report says so.

## Development

```bash
uv run pytest -n auto
uv run ruff check .
```

MIT license.
