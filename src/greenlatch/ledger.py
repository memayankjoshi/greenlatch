"""Append-only, hash-chained event log plus a content-addressed store for full outputs.

Several processes write here at once (the loop, host hooks, the MCP server), so every
append takes a file lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

STATE_DIR = ".greenlatch"
GENESIS = "0" * 64


def _digest(prev: str, body: dict) -> str:
    raw = prev + json.dumps(body, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class Ledger:
    def __init__(self, workspace: Path | str, wait: float = 120):
        self.wait = wait  # seconds to wait for the lock; hooks must not outlast their own timeout
        self.root = Path(workspace) / STATE_DIR
        self.path = self.root / "events.jsonl"
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(parents=True, exist_ok=True)
        ignore = self.root / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")

    @contextmanager
    def _lock(self):
        with open(self.root / "lock", "a+b") as handle:
            if os.name == "nt":
                import msvcrt

                # LK_LOCK gives up after 10 s and loses to writers that slip in between;
                # poll instead.
                deadline = time.monotonic() + self.wait
                while True:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() > deadline:
                            raise
                        time.sleep(0.02)
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                deadline = time.monotonic() + self.wait
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() > deadline:
                            raise
                        time.sleep(0.02)
                yield

    def torn(self) -> bool:
        """True when the last line is unfinished (a killed process or a full disk)."""
        if not self.path.exists() or not self.path.stat().st_size:
            return False
        with open(self.path, "rb") as handle:
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"

    def _set_aside(self) -> dict | None:
        """Under the lock: move an unfinished last line to a side file and note it in the chain."""
        if not self.torn():
            return None
        with open(self.path, "r+b") as handle:
            data = handle.read()
            cut = data.rfind(b"\n") + 1
            handle.truncate(cut)
        side = f"torn-{secrets.token_hex(4)}.part"
        (self.root / side).write_bytes(data[cut:])
        return {"file": side, "bytes": len(data) - cut}

    def _last(self) -> dict | None:
        if not self.path.exists():
            return None
        with open(self.path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            step = 4096
            while True:
                handle.seek(max(0, size - step))
                lines = handle.read().splitlines()
                if len(lines) > 1 or step >= size:
                    return json.loads(lines[-1]) if lines else None
                step *= 4

    def append(self, type: str, **data) -> dict:
        with self._lock():
            aside = self._set_aside()
            if aside:
                self._write("torn", **aside)
            return self._write(type, **data)

    def _write(self, type: str, **data) -> dict:
        last = self._last()
        body = {
            "seq": last["seq"] + 1 if last else 0,
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "type": type,
            "data": data,
        }
        prev = last["hash"] if last else GENESIS
        event = {**body, "prev": prev, "hash": _digest(prev, body)}
        with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def events(self, type: str | None = None) -> Iterator[dict]:
        if not self.path.exists():
            return
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                if not line.endswith("\n"):
                    return  # an unfinished last line; see torn()
                event = json.loads(line)
                if type is None or event["type"] == type:
                    yield event

    def verify(self) -> int | None:
        """Return the line number of the first broken link, or None when the chain is intact."""
        prev = GENESIS
        if not self.path.exists():
            return None
        with open(self.path, encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if not line.endswith("\n"):
                    try:  # complete JSON without its newline: changed, not cut short
                        json.loads(line)
                    except ValueError:
                        return None  # an unfinished last line is not tampering; see torn()
                    return number
                try:
                    event = json.loads(line)
                    body = {key: event[key] for key in ("seq", "ts", "type", "data")}
                    intact = event["prev"] == prev and event["hash"] == _digest(prev, body)
                except (ValueError, KeyError, TypeError):
                    intact = False
                if not intact:
                    return number
                prev = event["hash"]
        return None

    def put(self, text: str) -> str:
        blob = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
        target = self.blobs / blob
        if not target.exists():
            temp = target.with_suffix(f".{secrets.token_hex(8)}")  # threads may store the same text
            temp.write_text(text, encoding="utf-8", errors="replace", newline="")
            try:
                os.replace(temp, target)
            except PermissionError:
                # Windows: another process is storing the same content at this moment.
                temp.unlink(missing_ok=True)
                if not target.exists():
                    raise
        return blob

    def get(self, blob: str) -> str:
        if not (len(blob) == 16 and all(c in "0123456789abcdef" for c in blob)):
            raise KeyError(f"not a blob id: {blob!r}")
        try:
            with open(self.blobs / blob, encoding="utf-8", newline="") as handle:
                return handle.read()
        except FileNotFoundError:
            raise KeyError(f"no such blob: {blob}") from None

    def clip(self, text: str, head: int = 50, tail: int = 100, chars: int = 12_000) -> str:
        """Shorten text for a model. The full version stays readable as a blob."""
        lines = text.splitlines()
        if len(lines) <= head + tail and len(text) <= chars:
            return text
        blob = self.put(text)
        if len(lines) > head + tail:
            top, bottom = "\n".join(lines[:head]), "\n".join(lines[-tail:])
        else:
            top, bottom = text[: chars // 3], text[-(chars * 2 // 3) :]
        top, bottom = top[: chars // 3], bottom[-(chars * 2 // 3) :]
        note = f"[cut: {len(lines)} lines, {len(text)} chars in full; blob {blob}]"
        return f"{top}\n{note}\n{bottom}"
