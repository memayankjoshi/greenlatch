import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import greenlatch
from greenlatch.ledger import Ledger

ENV = {**os.environ, "PYTHONPATH": str(Path(greenlatch.__file__).parent.parent)}


def lines(ledger):
    return ledger.path.read_text(encoding="utf-8").split("\n")[:-1]


def test_chain_intact(tmp_path):
    led = Ledger(tmp_path)
    assert led.verify() is None
    for i in range(5):
        led.append("t", i=i)
    assert led.verify() is None
    assert [e["seq"] for e in led.events()] == list(range(5))


@pytest.mark.parametrize("how", ["edit", "delete", "swap"])
def test_tamper_detected_at_line(tmp_path, how):
    led = Ledger(tmp_path)
    for i in range(5):
        led.append("t", i=i)
    rows = lines(led)
    if how == "edit":
        rows[2] = rows[2].replace('"i": 2', '"i": 9')
        expected = 3
    elif how == "delete":
        del rows[2]
        expected = 3
    else:
        rows[2], rows[3] = rows[3], rows[2]
        expected = 3
    led.path.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="")
    assert led.verify() == expected


def _worker(root, tag):
    code = (
        "import sys;from greenlatch.ledger import Ledger;l=Ledger(sys.argv[1])\n"
        "for i in range(25): l.append('t', w=sys.argv[2], i=i)"
    )
    return subprocess.Popen([sys.executable, "-c", code, str(root), tag], env=ENV)


def test_concurrent_appends(tmp_path):
    Ledger(tmp_path)
    procs = [_worker(tmp_path, str(n)) for n in range(4)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    led = Ledger(tmp_path)
    assert [e["seq"] for e in led.events()] == list(range(100))
    assert led.verify() is None


@pytest.mark.parametrize("size", [5000, 70_000])
def test_big_event_then_append(tmp_path, size):
    led = Ledger(tmp_path)
    led.append("big", blob="x" * size)
    nxt = led.append("t")
    assert nxt["seq"] == 1 and led.verify() is None
    assert led.append("t")["seq"] == 2


def test_clip_short_unchanged(tmp_path):
    assert Ledger(tmp_path).clip("hello\nworld") == "hello\nworld"


def test_clip_long_roundtrips_crlf(tmp_path):
    led = Ledger(tmp_path)
    text = "\r\n".join(f"line {i}" for i in range(500)) + "\r\n"
    out = led.clip(text)
    assert len(out) < len(text) and "line 0" in out and "line 499" in out
    blob = out.split("blob ")[1].split("]")[0]
    assert led.get(blob) == text


def test_clip_single_long_line(tmp_path):
    led = Ledger(tmp_path)
    text = "x" * 100_000
    out = led.clip(text)
    assert len(out) < 13_000
    assert led.get(out.split("blob ")[1].split("]")[0]) == text


def test_get_rejects_traversal(tmp_path):
    led = Ledger(tmp_path)
    for bad in ("../x", "..", "A" * 16, ""):
        with pytest.raises(KeyError):
            led.get(bad)
    with pytest.raises(KeyError):
        led.get("0" * 16)


def test_events_are_json(tmp_path):
    led = Ledger(tmp_path)
    led.append("t", text="é\u2028")
    assert json.loads(lines(led)[0])["data"]["text"] == "é\u2028"


def test_threads_can_store_the_same_text_at_once(tmp_path):
    ledger, start = Ledger(tmp_path), threading.Barrier(8)

    def put(text):
        start.wait()
        return ledger.put(text)

    with ThreadPoolExecutor(8) as pool:
        for n in range(40):
            blobs = list(pool.map(put, [f"text {n}" * 500] * 8))
            assert len(set(blobs)) == 1 and ledger.get(blobs[0]) == f"text {n}" * 500
    assert not list((tmp_path / ".greenlatch" / "blobs").glob("*.*"))  # no temporary files left


def _tear(led):
    with open(led.path, "ab") as handle:
        handle.write(b'{"seq": 2, "ts": "20')


def test_torn_tail_is_kept_aside_and_the_chain_continues(tmp_path):
    led = Ledger(tmp_path)
    for i in range(2):
        led.append("t", i=i)
    _tear(led)
    assert led.torn() and [e["seq"] for e in led.events()] == [0, 1]
    nxt = led.append("t", i=2)
    assert nxt["seq"] == 3 and led.verify() is None and not led.torn()
    note = [e for e in led.events() if e["type"] == "torn"][0]
    side = led.root / note["data"]["file"]
    assert side.read_bytes() == b'{"seq": 2, "ts": "20' and note["seq"] == 2
    assert nxt["prev"] == note["hash"]


def test_torn_tail_is_reported_by_verify_but_tampering_still_is(tmp_path):
    led = Ledger(tmp_path)
    for i in range(3):
        led.append("t", i=i)
    _tear(led)
    assert led.verify() is None and led.torn()
    rows = led.path.read_bytes().split(b"\n")
    rows[1] = rows[1].replace(b'"i": 1', b'"i": 9')
    led.path.write_bytes(b"\n".join(rows))
    assert led.verify() == 2


def test_changed_last_line_without_newline_is_not_called_harmless(tmp_path):
    led = Ledger(tmp_path)
    for i in range(3):
        led.append("t", i=i)
    raw = led.path.read_bytes()
    led.path.write_bytes(raw[:-1])  # the last line is complete JSON, only its newline is gone
    assert led.verify() == 3 and led.torn()
    led.append("t", i=3)  # the bytes are kept aside, not lost
    assert next(led.root.glob("torn-*.part")).read_bytes() == raw.splitlines()[-1]


def test_lock_wait_is_a_parameter(tmp_path):
    import time

    led = Ledger(tmp_path, wait=0.2)
    with led._lock():
        other = Ledger(tmp_path, wait=0.2)
        start = time.monotonic()
        with pytest.raises(OSError), other._lock():
            pass
        assert time.monotonic() - start < 3


@pytest.mark.skipif(os.name != "nt", reason="msvcrt locking is Windows only")
def test_windows_lock_waits_instead_of_giving_up(tmp_path, monkeypatch):
    import msvcrt

    real, busy = msvcrt.locking, [30]

    def locking(fd, mode, size):
        if mode != msvcrt.LK_UNLCK and busy[0] > 0:
            busy[0] -= 1
            raise OSError(36, "Resource deadlock avoided")  # what a lost LK_LOCK retry raises
        return real(fd, mode, size)

    monkeypatch.setattr(msvcrt, "locking", locking)
    assert Ledger(tmp_path).append("t")["seq"] == 0 and busy[0] == 0
