"""Simulate a process exiting mid-write, then inspect attribution.

Two phases, exactly like a real crash + restart:

1. The parent process creates a fresh data directory (or uses ``--data-dir``),
   a lease and one *confirmed* good write ``crash-good`` covering [0, 64)
   with ``0x41``.
2. A worker subprocess opens the same store and issues ``crash-bad`` over
   [0, 64) whose payload shares its first 8 bytes with the good write
   (``0x41`` x8) and is ``0x42`` afterwards.  The store's test-only
   ``write_fault`` hook lands only the first 30 bytes, fsyncs them and calls
   ``os._exit(137)`` *inside the disk write*, before the SQLite transaction
   that records the event is committed.
3. The parent opens a new :class:`~app.store.Store` on the same files (the
   "restart") and runs ``forensics(0, 128)``.

Expected result:

* [0, 8)   disk still equals the last confirmed value -> source crash-good;
* [8, 30)  partial crash bytes (0x42) differ from the confirmed 0x41 ->
           待核对 (verify), 22 bytes;
* [30, 64) untouched confirmed bytes -> source crash-good;
* [64, 128) never written -> 未知.

Usage:

    python3 scripts/simulate_interruption.py --json
    python3 scripts/simulate_interruption.py --data-dir /data --disk-bytes 8192

The worker mode (``--worker``) is an internal entry point re-executed by the
parent; it is not meant to be called directly.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.store import Store  # noqa: E402

GOOD_BYTE = 0x41
BAD_PREFIX = bytes([GOOD_BYTE]) * 8
BAD_REST = bytes([0x42]) * 56
CRASH_PARTIAL = 30
CRASH_EXIT = 137


def worker(data_dir: str, disk_bytes: int) -> int:
    """Run the doomed write; the fault hook hard-exits inside ``_write_disk``."""
    cfg = {
        "disk_bytes": disk_bytes,
        "disk_path": os.path.join(data_dir, "disk.img"),
        "db_path": os.path.join(data_dir, "state.db"),
        "write_fault": {"partial_bytes": CRASH_PARTIAL, "exit_code": CRASH_EXIT},
    }
    store = Store(cfg)
    payload = (BAD_PREFIX + BAD_REST).hex()
    store.write(1, 0, 64, {"data_hex": payload}, "crash-bad")
    # Unreachable when the fault hook fires; a clean return means the injection
    # did not trigger and the "crash" did not happen.
    return 0


def run(data_dir: str, disk_bytes: int, as_json: bool) -> dict:
    cfg = {
        "disk_bytes": disk_bytes,
        "disk_path": os.path.join(data_dir, "disk.img"),
        "db_path": os.path.join(data_dir, "state.db"),
    }
    store = Store(cfg)
    store.acquire("A", 0, 64, "crash-lease")
    good = store.write(
        1, 0, 64, {"data_hex": (bytes([GOOD_BYTE]) * 64).hex()}, "crash-good"
    )
    assert good["status"] == "written"

    proc = subprocess.run(
        [sys.executable, os.path.abspath(__file__),
         "--worker", "--data-dir", data_dir, "--disk-bytes", str(disk_bytes)],
        capture_output=True,
        text=True,
        timeout=60,
    )

    # "Restart": a brand-new Store instance against the same volume files.
    reopened = Store(cfg)
    report = reopened.forensics(0, 128)
    disk_head = reopened.dump(0, 32)["hex"]

    result = {
        "data_dir": data_dir,
        "worker_returncode": proc.returncode,
        "worker_stderr_tail": proc.stderr[-500:],
        "crash_partial_bytes": CRASH_PARTIAL,
        "good_event_seq": good.get("event_seq"),
        "disk_0_32_hex": disk_head,
        "segments": report["segments"],
        "summary": report["summary"],
    }

    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"data dir: {data_dir}")
        print(f"worker exit code: {proc.returncode} (expected {CRASH_EXIT})")
        if proc.stderr.strip():
            print("worker stderr tail:", proc.stderr[-400:])
        print(f"disk[0:32] = {disk_head}")
        for seg in report["segments"]:
            if seg["state"] == "source":
                src = seg["source"]
                print(f"  [{seg['lo']:>3},{seg['hi']:>3}) {seg['length']:>3}B "
                      f"已溯源 {src['client_id']} {src['request_id']} "
                      f"{src['method']} # {src['seq']}")
            elif seg["state"] == "verify":
                src = seg["last_source"]
                print(f"  [{seg['lo']:>3},{seg['hi']:>3}) {seg['length']:>3}B "
                      f"待核对 (不符 {seg['mismatch_count']}B; 最近确认 "
                      f"{src['client_id']} {src['request_id']} {src['method']}) "
                      f"samples={seg['mismatches'][:4]}")
            else:
                print(f"  [{seg['lo']:>3},{seg['hi']:>3}) {seg['length']:>3}B 未知")
        print("summary:", report["summary"])

    # Hard assertions so the script is also usable as a self-check.
    assert proc.returncode == CRASH_EXIT, result["worker_stderr_tail"]
    states = [(s["lo"], s["hi"], s["state"]) for s in report["segments"]]
    assert (0, 8, "source") in states
    assert (8, 30, "verify") in states
    assert (30, 64, "source") in states
    assert (64, 128, "unknown") in states
    verify = next(s for s in report["segments"] if s["state"] == "verify")
    assert verify["mismatch_count"] == 22
    assert verify["last_source"]["request_id"] == "crash-good"
    assert report["summary"]["verify_bytes"] == 22
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="persistent data directory (default: fresh temp dir)")
    parser.add_argument("--disk-bytes", type=int, default=8192)
    parser.add_argument("--json", action="store_true", help="print one JSON report")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.worker:
        raise SystemExit(worker(args.data_dir or tempfile.mkdtemp(prefix="disk-crash-"),
                                args.disk_bytes))

    data_dir = args.data_dir or tempfile.mkdtemp(prefix="disk-crash-demo-")
    run(data_dir, args.disk_bytes, args.json)


if __name__ == "__main__":
    main()
