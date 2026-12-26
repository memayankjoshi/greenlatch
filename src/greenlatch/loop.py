"""The outer loop: drive hosts until greenlatch's own checks pass, then commit on a new branch.

Nothing a host says counts as evidence. Every task starts from a clean tree on a new branch, and a
task that does not pass is shelved as a patch blob in the ledger and reset away.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from . import hosts as hostmod
from .gate import CheckResult, Config, ConfigError, Guard, Task, run_checks, signature
from .gate import blocked_reason as _blocked
from .hosts import Host, Result, Usage, get, record
from .ledger import Ledger

RACE_BRANCH = "greenlatch-race"
# Config that can change what a check means; a passing change that touches it needs a human look.
SENSITIVE = ("pyproject.toml", "setup.cfg", "package.json", "tsconfig*.json", "Cargo.toml",
             "build.gradle*", "pom.xml", "Makefile", "vite.config.*", "deno.json*",
             "composer.json")  # fmt: skip
RULES = (
    "Greenlatch runs the checks itself after your reply; what you say about your work is not used. "
    "Existing test files are restored before the checks run and test-runner config cannot be "
    "added, so fix the code, not the check. Do not commit. If the goal is impossible, "
    "contradictory or blocked by the environment, stop and end your reply with "
    "`GREENLATCH: BLOCKED <reason>`. That is a good outcome; faking a pass is not."
)


class LoopError(RuntimeError):
    """A setup problem the user can fix."""


@dataclass
class Outcome:
    task: str
    status: str  # passed | failed | blocked | stopped
    reason: str
    host: str | None = None
    attempts: int = 0
    seconds: float = 0.0
    usd: float | None = None  # None when any host run did not report a cost
    usage: Usage = field(default_factory=Usage)
    commit: str | None = None
    review: str | None = None


# ---------------------------------------------------------------- git

def _git(root: Path, *args: str, input: str | None = None) -> str:
    try:
        done = subprocess.run(
            ["git", *args], cwd=root, input=input, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )  # fmt: skip
    except FileNotFoundError:
        raise LoopError("git is not installed or not on PATH") from None
    if done.returncode:
        raise LoopError(f"git {' '.join(args[:2])} failed: {(done.stderr or done.stdout).strip()}")
    return done.stdout


def _snap(root: Path) -> str:
    """Stage everything and return the tree id: an exact, restorable copy of the working tree."""
    _git(root, "add", "-A")
    return _git(root, "write-tree").strip()


def _head_tree(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD^{tree}").strip()


def _put_back(root: Path, tree: str = "HEAD") -> None:
    _git(root, "read-tree", "--reset", "-u", tree)
    _git(root, "clean", "-fdq")  # ignored files (.greenlatch, node_modules, .venv) stay


_DIFF = ("diff", "--no-ext-diff", "--no-color")


def _diff(root: Path, tree: str, *flags: str) -> str:
    return _git(root, *_DIFF, *flags, "HEAD", tree)


def _lines(root: Path, old: str, new: str) -> int:
    total = 0
    for row in _git(root, *_DIFF, "--numstat", old, new).splitlines():
        for n in row.split("\t")[:2]:
            total += int(n) if n.isdigit() else 100_000  # a binary file shows "-": large, not zero
    return total


def _ref(root: Path) -> str:
    try:
        return _git(root, "symbolic-ref", "-q", "HEAD").strip()
    except LoopError:
        return ""  # detached, as in a race worktree


def _refs(root: Path) -> dict[str, str]:
    fmt = "--format=%(refname) %(objectname)"
    out = _git(root, "for-each-ref", fmt, "refs/heads", "refs/stash")
    return dict(line.split(" ") for line in out.splitlines())


def _sensitive(root: Path, tree: str) -> list[str]:
    names = _diff(root, tree, "--name-only").splitlines()
    return [n for n in names if any(fnmatch.fnmatch(n.rsplit("/", 1)[-1], g) for g in SENSITIVE)]


def _dirty(root: Path) -> list[str]:
    """Changed paths outside .greenlatch. showUntrackedFiles=no must not hide files."""
    flags = ("--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    out = _git(root, "status", *flags, "--", ":(exclude).greenlatch")
    return [line[3:] for line in out.splitlines()]


def _preflight(root: Path, config: Config, tasks) -> None:
    if not tasks:
        raise LoopError("there are no tasks to run")
    try:
        _git(root, "rev-parse", "--verify", "HEAD")
    except LoopError:
        raise LoopError("greenlatch needs a git repository with at least one commit") from None
    if prefix := _git(root, "rev-parse", "--show-prefix").strip():
        raise LoopError(f"{prefix} is inside a repository: put greenlatch.toml in the repository's "
                        "top folder and run greenlatch from there")  # fmt: skip
    if _dirty(root):
        raise LoopError("the working tree has uncommitted changes: commit or stash them first")
    for task in tasks:
        if not (task.check or config.checks):
            raise LoopError(f"task {task.id!r} has no check, and greenlatch.toml has no [checks]")


def _stamp() -> str:
    """Unique even when two runs start in the same second."""
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


# ---------------------------------------------------------------- one task

class _Budget:
    """The wall clock and spend shared by every task it covers."""

    def __init__(self, minutes: float, usd: float | None):
        self.minutes, self.limit, self.spent = minutes, usd, 0.0
        self.end, self.blind = time.monotonic() + minutes * 60, set()

    def seconds(self) -> float:
        return self.end - time.monotonic()

    def usd(self) -> float | None:
        return None if self.limit is None else max(self.limit - self.spent, 0.0)

    def done(self) -> bool:
        over = self.limit is not None and self.spent >= self.limit
        return self.seconds() <= 0 or over or hostmod.CANCEL.is_set()

    def why(self) -> str:
        if hostmod.CANCEL.is_set():
            return "interrupted"
        if self.seconds() <= 0:
            return f"time limit of {self.minutes:g} min reached"
        return f"cost limit of ${self.limit:g} reached"


def _checks(config: Config, task: Task) -> dict[str, str]:
    name = "task"
    while name in config.checks:  # a config check must never replace the task's own
        name += "_"
    return {**({name: task.check} if task.check else {}), **config.checks}


class _Job:
    def __init__(self, root, config: Config, ledger: Ledger, task: Task, budget, say):
        self.root, self.config, self.ledger, self.task = root, config, ledger, task
        self.budget, self.say = budget, say
        self.checks = _checks(config, task)
        self.guard = Guard(root, config.rules.frozen, task.thaw, self.checks.values())
        self.ref, self.base = _ref(root), _git(root, "rev-parse", "HEAD").strip()
        self.refs = _refs(root)
        self.switched: list[str] = []
        self.start, self.attempts, self.usage, self.usd = time.monotonic(), 0, Usage(), 0.0

    def call(self, host: Host, prompt: str, mode: str = "edit", session: str | None = None):
        limits = self.config.limits
        res = host.run(
            prompt, self.root, mode, session, max(self.budget.seconds(), 1),
            limits.silence * 60, self.budget.usd(),
        )  # fmt: skip
        self.usage += res.usage
        if res.usd is None:
            self.usd = None
            if self.budget.limit is not None and str(host) not in self.budget.blind:
                self.budget.blind.add(str(host))
                self.say(f"{host} reports no cost, so the cost limit cannot be enforced for it")
        else:
            self.budget.spent += res.usd
            self.usd = None if self.usd is None else self.usd + res.usd
        record(self.ledger, host, mode, prompt, res, task=self.task.id, attempt=self.attempts)
        self._pin_head()
        return res

    def _pin_head(self) -> None:
        """A host that committed or switched branch is undone: greenlatch makes the only commit."""
        if (_ref(self.root), _git(self.root, "rev-parse", "HEAD").strip()) == (self.ref, self.base):
            return
        if (now := _ref(self.root)) != self.ref and now not in self.switched:
            self.switched.append(now or "a detached commit")
        if self.ref:
            _git(self.root, "symbolic-ref", "HEAD", self.ref)
            _git(self.root, "update-ref", self.ref, self.base)
        else:
            _git(self.root, "update-ref", "--no-deref", "HEAD", self.base)

    def check(self) -> CheckResult:
        """Run the checks, then return to the exact tree they started from: no by-products."""
        tree = _snap(self.root)
        try:
            limits = self.config.limits
            result = run_checks(self.root, self.checks, self.ledger, limits.check_minutes)
            if touched := self.guard.restore():  # a background process or a new npm pre/post script
                why = f"protected files changed while the check was running: {', '.join(touched)}"
                result = replace(result, ok=False, output=f"{result.output}\n{why}",
                                 signature=signature(why))  # fmt: skip
            return result
        finally:
            _put_back(self.root, tree)

    def outcome(self, status, reason, host=None, commit=None, review=None) -> Outcome:
        seconds = round(time.monotonic() - self.start, 1)
        now = _refs(self.root)
        moved = sorted(k for k in now.keys() | self.refs.keys() if now.get(k) != self.refs.get(k))
        if moved := [k for k in moved if k != self.ref]:  # never undone: the user may be working
            reason += f" (branches changed during the run: {', '.join(moved)})"
        if self.switched:
            reason += f" (switched to {', '.join(self.switched)}; its files may be in the tree)"
        return Outcome(self.task.id, status, reason, host, self.attempts, seconds,
                       self.usd, self.usage, commit, review)  # fmt: skip

    def drop(self, status: str, reason: str, host=None, reset: bool = True) -> Outcome:
        """End without a pass: keep the changes as a patch blob, then clear the tree."""
        tree = _snap(self.root)
        patch = None
        if tree != _head_tree(self.root):
            patch = self.ledger.put(_diff(self.root, tree, "--binary"))
        self.ledger.append("task_end", task=self.task.id, status=status, reason=reason, patch=patch)
        if reset:
            _put_back(self.root)
        self.say(f"[{self.task.id}] {status}: {reason}")
        return self.outcome(status, reason, host)


def _prompt(job: _Job, failure: CheckResult | None, restored: list[str], stat: str, resume: bool):
    if resume and failure:
        parts = [f"Greenlatch ran the checks again and they still fail:\n{failure.output}"]
    else:
        commands = "\n".join(f"  {cmd}" for cmd in job.checks.values())
        parts = [f"Goal: {job.task.goal}", f"Checks that greenlatch will run:\n{commands}", RULES]
        if stat:
            parts.append(f"Changes already in the working tree (git diff --stat):\n{stat}")
        if failure:
            parts.append(f"Latest failing check ({failure.command}):\n{failure.output}")
    if restored:
        files = ", ".join(restored)
        parts.append(f"Greenlatch put back these protected files you had changed: {files}")
    return "\n\n".join(parts)


def _work(job: _Job, hosts) -> Outcome:
    limits, root = job.config.limits, job.root
    base = job.check()
    job.ledger.append("baseline", task=job.task.id, ok=base.ok, signature=base.signature)
    note = "the check passed before any work, so it does not prove the change. " if base.ok else ""
    failure, restored, why, seen = None, [], "", set()
    for spec in hosts:
        host, session = get(spec, job.config), None
        for _ in range(limits.attempts):
            if job.budget.done():
                return job.drop("stopped", job.budget.why())
            before = _snap(root)
            stat = _diff(root, before, "--stat")
            prompt = _prompt(job, failure, restored, stat, resume=session is not None)
            job.attempts += 1
            res: Result = job.call(host, prompt, "edit", session)
            session = res.session
            if reason := _blocked(res.text):
                return job.drop("blocked", reason, str(host))
            if res.error and _snap(root) == before:
                why = f"{host}: {res.error}"
                job.say(f"[{job.task.id}] {why}; trying the next host")
                break
            restored = job.guard.restore()
            tree = _snap(root)
            result = job.check()
            if result.ok and tree == _head_tree(root) and not base.ok:
                return job.drop("failed", "the check passes with no tracked change after failing "
                                "at first: it is flaky, or an ignored file (node_modules, .venv) "
                                "was patched", str(host))  # fmt: skip
            if result.ok:
                return _pass(job, host, session, tree, note)
            failure = result
            why = f"{result.name} failed (exit {result.code}), last host {host}"
            if restored:
                files = ", ".join(restored)
                why += f"; greenlatch undid changes to {files} (--thaw if they are the job)"
            job.say(f"[{job.task.id}] {host} attempt {job.attempts}: {why}")
            if (result.signature, tree) in seen:
                break  # same failure, same diff: this host is going nowhere
            seen.add((result.signature, tree))
    if job.budget.done():
        return job.drop("stopped", job.budget.why())
    return job.drop("failed", note + (why or "no host could be used"))


def _hand(job: _Job, tree: str) -> tuple[list[str], str]:
    touched = _sensitive(job.root, tree)
    note = f"review by hand: changed {', '.join(touched)}, which can affect the checks. "
    return touched, note if touched else ""


def _commit(job: _Job, tree: str) -> tuple[str, str]:
    """Commit the tree. Hooks can change it, so the checks run again on what was committed."""
    goal = (job.task.goal.strip().splitlines() or [job.task.id])[0][:72]
    before = _git(job.root, "rev-parse", "HEAD").strip()
    message = f"{goal}\n\nChecks: {', '.join(job.checks.values())}\n"
    _git(job.root, "commit", "-q", "-F", "-", input=message)
    if _head_tree(job.root) != tree:
        _put_back(job.root)
        if not job.check().ok:
            _git(job.root, "reset", "--soft", before)
            raise LoopError("commit hooks changed the files and the checks fail on the result")
        tree = _head_tree(job.root)
    return _git(job.root, "rev-parse", "HEAD").strip(), tree


def _pass(job: _Job, host: Host, session: str | None, tree: str, note: str) -> Outcome:
    tree, review = _review(job, host, session, tree, _hand(job, tree)[0])
    commit, note = None, note + _hand(job, tree)[1]
    if tree != _head_tree(job.root):
        try:
            commit, tree = _commit(job, tree)
        except LoopError as error:
            return job.drop("failed", f"{note}commit refused: {error}", str(host))
    digest = _hash(job.task, job.config, job.checks)
    job.ledger.append("task_passed", task=job.task.id, commit=commit, hash=digest, tree=tree,
                      host=str(host), attempts=job.attempts)  # fmt: skip
    reason = note + ("checks pass" if commit else "checks pass, nothing to commit")
    _put_back(job.root)
    job.say(f"[{job.task.id}] passed: {reason}")
    return job.outcome("passed", reason, str(host), commit, review)


# ---------------------------------------------------------------- review

def _blocking(text: str) -> list[str] | None:
    """The `blocking` list from the first JSON object that has one, else None."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("blocking"), list):
            return [str(item) for item in value["blocking"] if str(item).strip()]
    return None


def _review(job: _Job, author: Host, session: str | None, tree: str, touched: list[str]):
    """One review, and at most one fix round. Never turns a pass into a failure."""
    if not job.config.review:
        return tree, None
    if job.budget.done():
        return tree, f"review skipped: {job.budget.why()}"
    try:
        reviewer = get(job.config.review, job.config)
    except ConfigError as error:
        return tree, f"review skipped: {error}"
    diff = job.ledger.clip(_diff(job.root, tree), head=300, tail=600, chars=60_000)
    hand = f"\nIt touches {', '.join(touched)}, which can affect the checks." if touched else ""
    commands = "\n".join(f"  {cmd}" for cmd in job.checks.values())
    asked = (
        f"Review this change.\nGoal: {job.task.goal}\nChecks that pass:\n{commands}{hand}\n\n"
        f"Diff:\n{diff}\n\nList only defects that make the change wrong, unsafe or incomplete, "
        "or special-cased to satisfy the check. Answer with one JSON object: "
        '{"blocking": ["..."]}. Use an empty list when there are none.'
    )
    res = job.call(reviewer, asked, "read")
    if res.error:
        return tree, f"reviewer failed: {res.error}"
    found = _blocking(res.text)
    if found is None:
        return tree, "review gave no JSON verdict"
    if not found:
        return tree, "nothing blocking"
    listed = "; ".join(found)
    if job.budget.done():
        return tree, f"asked for changes: {listed}; no fix round, {job.budget.why()}"
    fix = f"Goal: {job.task.goal}\nA reviewer found blocking defects:\n- " + "\n- ".join(found)
    before = _snap(job.root)
    res = job.call(author, fix + "\nFix them, keep the checks passing, and do not commit.",
                   "edit", session)  # fmt: skip
    job.guard.restore()
    if _snap(job.root) == before:  # files changed despite an error: still checked
        _put_back(job.root, tree)
        return tree, (f"asked for changes: {listed}; no fix ({res.error or 'no change made'}), "
                      "kept the passing tree")  # fmt: skip
    if job.check().ok:
        return _snap(job.root), (
            f"asked for changes: {listed}; the fix round passed the checks (not reviewed again)"
        )
    _put_back(job.root, tree)
    return tree, f"asked for changes: {listed}; the fix broke the checks, kept the passing tree"


def _task(root, config, ledger, task, hosts, budget, say) -> Outcome:
    job = _Job(root, config, ledger, task, budget, say)
    try:
        return _work(job, hosts)
    except KeyboardInterrupt:
        job.drop("stopped", "interrupted by the user", reset=False)
        raise


# ---------------------------------------------------------------- run and race

def _hash(task: Task, config: Config, checks: dict[str, str]) -> str:
    """The goal, every effective check and the thaw list: a changed one is a different task."""
    key = json.dumps([task.goal, checks, list(task.thaw), list(config.rules.frozen)])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _already_passed(root: Path, ledger: Ledger, config: Config, task: Task) -> str | None:
    digest = _hash(task, config, _checks(config, task))
    for event in ledger.events("task_passed"):
        data = event["data"]
        if data["task"] == task.id and data["hash"] == digest and data["commit"]:
            try:
                _git(root, "merge-base", "--is-ancestor", data["commit"], "HEAD")
                return data["commit"]
            except LoopError:
                continue
    return None


def run(root, config: Config, ledger: Ledger, tasks, say=print) -> list[Outcome]:
    """Run tasks in order on a new `greenlatch/...` branch. The original branch is never touched.

    A task already passed on this history (same goal and check) is skipped, so an interrupted
    run resumes by running again from the greenlatch branch.
    """
    root, tasks = Path(root), list(tasks)
    _preflight(root, config, tasks)
    _git(root, "switch", "-c", f"greenlatch/{tasks[0].id}-{_stamp()}")
    budget, outcomes, stop = _Budget(config.limits.minutes, config.limits.usd), [], None
    for task in tasks:
        if not stop and budget.done():
            stop = budget.why()
        if stop:
            outcomes.append(Outcome(task.id, "stopped", stop))
        elif commit := _already_passed(root, ledger, config, task):
            say(f"[{task.id}] already passed in {commit[:8]}, skipping")
            outcomes.append(Outcome(task.id, "passed", "already passed earlier", commit=commit))
        else:
            outcomes.append(_task(root, config, ledger, task, config.build, budget, say))
            if outcomes[-1].status == "stopped":
                stop = outcomes[-1].reason
    return outcomes


def _join(threads: list[threading.Thread]) -> None:
    """Start and wait. Short joins, because a plain join() ignores Ctrl+C on Windows."""
    for thread in threads:
        thread.start()
    try:
        while any(thread.is_alive() for thread in threads):
            threads[0].join(0.2)
    except KeyboardInterrupt:
        hostmod.CANCEL.set()  # stop the agents before their clones are removed
        for thread in threads:
            thread.join()
        raise


def _clone(root: Path, dest: Path, base: str) -> None:
    """An independent copy: no worktree link back, and no remote to push to or fetch from."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "clone", "-q", "--local", "--no-checkout", str(root), str(dest))
    _git(dest, "remote", "remove", "origin")
    for key in ("user.name", "user.email", "core.autocrlf", "core.eol"):
        try:
            _git(dest, "config", key, _git(root, "config", "--local", "--get", key).strip())
        except LoopError:
            pass  # not set in the repo itself
    _git(dest, "checkout", "-q", "-b", RACE_BRANCH, base)


def _unlock(func, path, _error) -> None:
    os.chmod(path, stat.S_IWRITE)  # git packs are read-only, which Windows refuses to delete
    func(path)


def _adopt(root: Path, clone: Path, name: str) -> str:
    """Bring the winner's branch into the main repo, and check it out if the folder is clean."""
    _git(root, "fetch", "-q", str(clone), f"+refs/heads/{RACE_BRANCH}:refs/heads/{name}")
    if changed := _dirty(root):
        return f"; branch {name} was not checked out: the main folder changed: {', '.join(changed)}"
    _git(root, "switch", "-q", name)
    return ""


def race(root, config: Config, ledger: Ledger, task: Task, say=print) -> Outcome:
    """Run one task on every build host at once, each in its own fresh local clone.

    Clones live in ~/.greenlatch/race, with their remote removed and no way back to the main repo.
    A fresh clone has tracked files only: ignored setup such as node_modules or .venv is not
    there, so checks that need it must be able to build it, and local git hooks do not run.
    All hosts share the same deadline; the cost limit is split evenly. The passing result with
    the fewest changed lines wins (ties go to the faster one) and lands on a new
    `greenlatch/<task>-race-...` branch; the other passing patches are kept as ledger blobs.
    """
    root, hosts = Path(root), config.build
    if len(hosts) < 2:
        raise LoopError("a race needs at least two hosts in [hosts].build")
    _preflight(root, config, [task])
    base, limits, stamp = _git(root, "rev-parse", "HEAD").strip(), config.limits, _stamp()
    usd = None if limits.usd is None else limits.usd / len(hosts)
    name = f"{task.id}-{stamp}"
    clones = [Path.home() / ".greenlatch" / "race" / f"{name}-{n}" for n in range(len(hosts))]
    outs: list[Outcome] = [Outcome(task.id, "failed", "did not run")] * len(hosts)

    def work(n: int) -> None:
        try:
            outs[n] = _task(clones[n], config, ledger, task, [hosts[n]],
                            _Budget(limits.minutes, usd), say)  # fmt: skip
        except Exception as error:  # one host's crash must not sink the others
            outs[n] = Outcome(task.id, "failed", str(error))
        outs[n].host = outs[n].host or hosts[n]

    hostmod.CANCEL.clear()
    try:
        for clone in clones:
            _clone(root, clone, base)
        _join([threading.Thread(target=work, args=(n,)) for n in range(len(hosts))])
        size = {n: _lines(clones[n], base, o.commit) if o.commit else 0 for n, o in enumerate(outs)}
        won = sorted((n for n, o in enumerate(outs) if o.status == "passed"),
                     key=lambda n: (size[n], outs[n].seconds))  # fmt: skip
        for n in won[1:]:
            if outs[n].commit:
                patch = ledger.put(_git(clones[n], *_DIFF, "--binary", base, outs[n].commit))
                ledger.append("task_end", task=task.id, status="lost-race", host=outs[n].host,
                              reason="another host's smaller change won", patch=patch)  # fmt: skip
        note = ""
        if won and outs[won[0]].commit:
            note = _adopt(root, clones[won[0]], f"greenlatch/{task.id}-race-{stamp}")
    finally:
        kw = {"onexc" if sys.version_info >= (3, 12) else "onerror": _unlock}
        for clone in clones:
            try:
                if clone.exists():
                    shutil.rmtree(clone, **kw)
            except OSError as error:  # a file still in use must not cost the user the result
                say(f"could not delete {clone}: {error}")
    if won:
        win = outs[won[0]]
        win.reason += f" (won the race with {size[won[0]]} changed lines){note}"
        return win
    reasons = "; ".join(f"{o.host}: {o.reason}" for o in outs)
    status = "stopped" if any(o.status == "stopped" for o in outs) else "failed"
    if all(o.status == "blocked" for o in outs):
        status = "blocked"
    costs = [o.usd for o in outs]
    return Outcome(
        task.id, status, reasons, None, sum(o.attempts for o in outs),
        max(o.seconds for o in outs), None if None in costs else sum(costs),
        sum((o.usage for o in outs), Usage()),
    )  # fmt: skip
