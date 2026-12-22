---
name: greenlatch
description: Use when asked to run until tests pass, verify work with real checks, get a second opinion from another agent, or do cited research. Wraps the greenlatch CLI and MCP tools.
---

# greenlatch

greenlatch decides when work is done by running the checks in `greenlatch.toml` itself. What you say about your
work is never evidence. If a greenlatch call is denied, the reason says what to do instead.

## CLI (run from the project root)

- `greenlatch run "<goal>"`: loop a host agent on the goal until `[checks]` exit 0, within the limits.
- `greenlatch race "<goal>"`: try the goal on several hosts at once, each in its own clone, and keep the smallest passing change.
- `greenlatch research "<question>"`: cited research; every claim must trace to a fetched source.

## MCP tools (server `greenlatch`)

- `read`: file with `12:a3f|code` anchors; use ranges for big files.
- `edit`: edits that cite those anchors; all apply or none. Re-read after a stale-anchor error.
- `run`: a shell command under greenlatch's policy; output is clipped.
- `blob`: fetch the full text behind a clipped output by its id.
- `check`: run `[checks]` now. Do this before saying you are done.
- `consult`: ask another host for a second opinion on a plan or diff (read-only).

## Rules

- Change the code, not the check. `greenlatch run` puts existing tests back; `greenlatch.toml` is off limits.
- Cannot finish honestly? End with `GREENLATCH: BLOCKED <reason>`.
- Never `git push --force`, delete outside the project, or read secrets; greenlatch will deny it.
