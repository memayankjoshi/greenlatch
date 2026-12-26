"""Command line entry point. Imports are local so that `greenlatch hook` starts fast."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import __version__


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="greenlatch", description="One harness for every coding agent.", allow_abbrev=False
    )
    parser.add_argument("--version", action="version", version=f"greenlatch {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=text, description=text, allow_abbrev=False)

    for name, text in (
        ("run", "Work on a goal, or on the tasks in greenlatch.toml, until the checks pass"),
        ("race", "Give one goal to several hosts at once and keep the smallest passing change"),
    ):
        sub = add(name, text)
        sub.add_argument("goal", nargs="?", help="what to do; leave out to use [[task]] entries")
        sub.add_argument("--task", help="run only this task id from greenlatch.toml")
        sub.add_argument("--check", help="command that must exit 0 for the goal to count as done")
        sub.add_argument("--thaw", action="append", default=[], metavar="GLOB",
                         help="protected file the goal may change, e.g. a test or a file that "
                         "the check command names (repeatable)")  # fmt: skip
        sub.add_argument("--hosts", help="comma-separated, e.g. claude:sonnet,codex#high")
        sub.add_argument("--review", help="host that reviews the passing change")

    sub = add("research", "Answer a question with a report whose quotes were checked by code")
    sub.add_argument("question")
    sub.add_argument("--tier", type=int, choices=(1, 2, 3), default=2, help="1 quick, 3 deep")
    sub.add_argument("--hosts", help="comma-separated hosts")
    sub.add_argument("--out", type=Path, help="output folder (default research/<question>)")

    for name, text in (
        ("init", "Connect agents in this project to greenlatch (hooks, tools, instructions)"),
        ("remove", "Undo init"),
    ):
        sub = add(name, text)
        sub.add_argument("--hosts", help="comma-separated (default: every host found on PATH)")

    add("check", "Run the checks from greenlatch.toml once")
    sub = add("log", "Summarise recorded runs and test the log for edits")
    sub.add_argument("--last", action="store_true", help="show the last prompt and answer in full")
    add("doctor", "Show which hosts are installed and what the project is set up to do")
    add("quota", "Show the last usage each host reported and when it resets")
    add("mcp", "Serve greenlatch's tools over MCP on stdio (started by hosts)")
    add("hook", "Answer a host's hook call (started by hosts)").add_argument("host")
    return parser


def _root() -> Path:
    here = Path.cwd().resolve()
    for folder in (here, *here.parents):
        if (folder / "greenlatch.toml").exists() or (folder / ".git").exists():
            return folder
    return here


def _slug(text: str) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return words[:40].rstrip("-") or "task"


def _money(usd: float | None) -> str:
    return "cost not reported" if usd is None else f"${usd:.4f}"


def _split(hosts: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (hosts or "").split(",") if part.strip())


def _configured(args, root: Path):
    from .gate import load

    config = load(root)
    if _split(args.hosts):
        config = replace(config, build=_split(args.hosts))
    if getattr(args, "review", None):
        config = replace(config, review=args.review)
    return config


def _work(args, root: Path) -> int:
    from . import loop
    from .gate import ConfigError, Task
    from .ledger import Ledger

    config = _configured(args, root)
    if args.goal and args.task:
        raise ConfigError("give a goal or --task, not both")
    if args.goal:
        tasks = [Task(id=_slug(args.goal), goal=args.goal, check=args.check, thaw=tuple(args.thaw))]
    else:
        tasks = [task for task in config.tasks if args.task in (None, task.id)]
        if args.check or args.thaw:
            raise ConfigError("--check and --thaw go with a goal; "
                              "tasks set theirs in greenlatch.toml")  # fmt: skip
        if not tasks:
            raise ConfigError(
                f"no task {args.task!r} in greenlatch.toml"
                if args.task
                else "no goal and no [[task]]"
            )
    if args.command == "race":
        if len(tasks) != 1:
            raise ConfigError("race works on one goal; pick a task with --task")
        outcomes = [loop.race(root, config, Ledger(root), tasks[0])]
    else:
        outcomes = loop.run(root, config, Ledger(root), tasks)
    print()
    for item in outcomes:
        where = f" by {item.host}" if item.host and item.status == "passed" else ""
        print(
            f"{item.status.upper():8} {item.task}{where}  "
            f"{item.attempts} attempt(s), {item.seconds:.0f} s, {_money(item.usd)}"
        )
        if item.reason:
            print(f"         {item.reason}")
        if item.review:
            print(f"         review: {item.review}")
    return 0 if all(item.status == "passed" for item in outcomes) else 1


def _research(args, root: Path) -> int:
    from . import research
    from .ledger import Ledger

    out = args.out or root / "research" / _slug(args.question)
    config = _configured(args, root)
    research.run(args.question, config, Ledger(root), out, tier=args.tier)
    print(f"\nReport: {out / 'report.md'}")
    return 0


def _check(root: Path) -> int:
    from .gate import load, run_checks
    from .ledger import Ledger

    config = load(root)
    result = run_checks(root, config.checks, Ledger(root), config.limits.check_minutes)
    if result.ok:
        print("All checks passed.")
        return 0
    print(f"{result.output}\n\nFAILED {result.name}: {result.command}")
    return 1


def _log(root: Path, last: bool) -> int:
    from .ledger import STATE_DIR, Ledger

    if not (root / STATE_DIR).exists():
        print("Nothing recorded here yet.")
        return 0
    ledger = Ledger(root)
    if last:
        for event in list(ledger.events("host_run"))[-1:]:
            data = event["data"]
            for part in ("prompt", "answer"):
                print(f"--- {part} ({data['host']})\n{ledger.get(data[part])}\n")
        return 0
    broken = ledger.verify()
    if broken:
        print(f"The log was changed after it was written: first broken entry is line {broken}.")
        return 1
    if ledger.torn():
        print("The last log line is incomplete or changed: a write was cut off.")
        return 1
    hosts: dict[str, list] = {}
    tasks: dict[str, str] = {}
    denied = 0
    for event in ledger.events():
        data = event["data"]
        if event["type"] == "host_run":
            row = hosts.setdefault(data["host"], [0, 0, 0, 0, 0.0, 0])
            usage = data.get("usage") or {}
            row[0] += 1
            row[1] += usage.get("input", 0)
            row[2] += usage.get("cached", 0)
            row[3] += usage.get("output", 0)
            row[4] += data.get("usd") or 0.0
            row[5] += data.get("usd") is None
        elif event["type"] in ("task_passed", "task_end"):
            tasks[data["task"]] = data.get("status", "passed")
        elif event["type"] == "denied":
            denied += 1
    for task, status in tasks.items():
        print(f"{status:8} {task}")
    if hosts:
        print(f"\n{'host':32} {'runs':>5} {'input':>10} {'cached':>7} {'output':>8}  cost")
    for name, (runs, given, cached, output, usd, unknown) in sorted(hosts.items()):
        share = f"{cached / given:.0%}" if given else "-"
        cost = f"${usd:.4f}" + (f" + {unknown} run(s) not reported" if unknown else "")
        print(f"{name:32} {runs:5} {given:10,} {share:>7} {output:8,}  {cost}")
    print(f"\n{denied} action(s) refused by the policy. The log is intact.")
    return 0


def _doctor(root: Path) -> int:
    from .gate import load
    from .hosts import BUILTIN, get

    config = load(root)
    print(f"project  {root}")
    for name in (*BUILTIN, *config.hosts):
        print(f"{'found' if get(name, config).available() else 'missing':8} {name}")
    print(f"checks   {', '.join(config.checks) or 'none: add [checks] to greenlatch.toml'}")
    print(f"build    {' then '.join(config.build)}")
    print(f"review   {config.review or 'off'}")
    return 0


def _quota(root: Path) -> int:
    from . import quota
    from .gate import load
    from .hosts import BUILTIN, get

    config, saved, now = load(root), quota.load(), time.time()
    for name in dict.fromkeys((*BUILTIN, *config.hosts)):
        if not get(name, config).available():
            continue
        reading = saved.get(name) if name not in config.hosts else None
        if not reading:
            print(f"{name:12} unknown")
            continue
        age = max(now - reading["seen"], 0) / 60
        until = quota.used_up_until(name)
        state = f"used up until {quota.when(until)}" if until else "available"
        print(f"{name:12} {state} (read {age:.0f} min ago)")
        for window, (used, resets) in reading["windows"].items():
            share = "usage not reported" if used is None else f"{used:.0%} used"
            line = f"{share}, resets {quota.when(resets)}"
            if resets <= now:
                line = "reset since this reading"
            print(f"{'':12} {window.replace('_', ' '):12} {line}")
    return 0


def _connect(args, root: Path) -> int:
    from . import install
    from .hosts import BUILTIN

    hosts = list(_split(args.hosts))
    unknown = [name for name in hosts if name not in BUILTIN]
    if unknown:
        known = ", ".join(BUILTIN)
        print(f"greenlatch: unknown host {unknown[0]!r}. Known: {known}", file=sys.stderr)
        return 2
    if not hosts:
        hosts = [n for n, host in BUILTIN.items() if args.command == "remove" or host().available()]
    if not hosts:
        print("greenlatch: no agent CLI found on PATH; name one with --hosts", file=sys.stderr)
        return 2
    action = install.init if args.command == "init" else install.remove
    print("\n".join(action(root, hosts)))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        os.environ.pop(name, None)  # set inside git hooks; they would redirect git in race clones
    if argv[:1] == ["hook"] and len(argv) == 2:
        from .hook import main as hook

        sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # hosts send UTF-8 everywhere
        return hook(argv[1], sys.stdin, sys.stdout, sys.stderr)

    args = _parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        # Agent output can hold characters a Windows console code page lacks.
        stream.reconfigure(errors="replace", line_buffering=True)
    root = _root()
    try:
        match args.command:
            case "run" | "race":
                return _work(args, root)
            case "research":
                return _research(args, root)
            case "init" | "remove":
                return _connect(args, root)
            case "check":
                return _check(root)
            case "log":
                return _log(root, args.last)
            case "doctor":
                return _doctor(root)
            case "quota":
                return _quota(root)
            case "mcp":
                from .mcp import serve

                serve(root)
        return 0
    except KeyboardInterrupt:
        print("\ngreenlatch: stopped", file=sys.stderr)
        return 130
    except Exception as error:
        from .gate import ConfigError
        from .loop import LoopError
        from .research import ResearchError

        if isinstance(error, (ConfigError, LoopError, ResearchError)):
            print(f"greenlatch: {error}", file=sys.stderr)
            return 2
        raise
