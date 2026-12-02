"""Tests for byte-source forensics: attribution, rules and crash detection."""

import json
import os
import subprocess
import sys
import threading

import pytest

from app import create_app
from app.store import Store

DISK = 4096
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO_ROOT, "scripts")


@pytest.fixture()
def cfg(tmp_path):
    return {
        "disk_bytes": DISK,
        "disk_path": str(tmp_path / "disk.img"),
        "db_path": str(tmp_path / "state.db"),
    }


@pytest.fixture()
def store(cfg):
    return Store(cfg)


@pytest.fixture()
def client(cfg):
    app = create_app(Store(cfg))
    app.config.update(TESTING=True)
    return app.test_client()


def pat(byte: int, n: int) -> dict:
    return {"data_hex": (bytes([byte]) * n).hex()}


def seg_index(rep):
    return {(s["lo"], s["hi"]): s for s in rep["segments"]}


# ------------------------------------------------------------- attribution
def test_interleaved_overwrites_latest_confirmed_wins(store):
    store.acquire("A", 0, 256, "rA")
    store.write(1, 0, 64, pat(0x41, 64), "a-base")
    store.handoff(1, "B", 64, "h1")            # A [0,64), B lease 2 [64,256)
    store.write(2, 64, 128, pat(0x42, 64), "b-1")
    store.write(1, 0, 32, pat(0x43, 32), "a-new")
    # Identical bytes under two request ids: the newer request is the source.
    same = {"text": "SAMEBYTE"}
    store.write(2, 64, 72, same, "b-same-1")
    store.write(2, 64, 72, same, "b-same-2")

    rep = store.forensics(0, 128)
    idx = seg_index(rep)
    assert rep["summary"]["verify_bytes"] == 0
    assert (0, 32) in idx and idx[(0, 32)]["source"]["request_id"] == "a-new"
    assert idx[(0, 32)]["source"]["client_id"] == "A"
    assert idx[(0, 32)]["source"]["method"] == "普通写入"
    assert idx[(32, 64)]["source"]["request_id"] == "a-base"
    assert idx[(64, 72)]["source"]["request_id"] == "b-same-2"
    assert idx[(64, 72)]["source"]["seq"] > idx[(64, 72)]["source"]["seq"] - 1
    assert idx[(72, 128)]["source"]["request_id"] == "b-1"

    # A small sub-range query is exact and range-local.
    sub = store.forensics(64, 72)
    assert [(s["lo"], s["hi"]) for s in sub["segments"]] == [(64, 72)]
    assert sub["segments"][0]["source"]["request_id"] == "b-same-2"
    assert sub["hex"] == "53414d4542595445"  # "SAMEBYTE"

    # Never-written bytes are unknown, including past the leased span.
    tail = store.forensics(128, 256)
    assert all(s["state"] == "unknown" for s in tail["segments"])
    far = store.forensics(256, 4096)
    assert far["summary"]["unknown_bytes"] == 3840
    assert far["hex"] == "00" * 3840


def test_hold_registration_rejection_and_replay_never_change_source(store):
    store.acquire("A", 0, 128, "r1")
    assert store.write(1, 0, 128, pat(0x41, 128), "w1")["status"] == "written"

    # Merely registering a hold parks bytes but touches neither disk nor ledger.
    held = store.hold(1, 16, 48, pat(0x58, 32), "h1")
    assert held["status"] == "held"
    rep = store.forensics(16, 48)
    assert rep["segments"][0]["state"] == "source"
    assert rep["segments"][0]["source"]["request_id"] == "w1"
    assert rep["hex"] == "41" * 32

    # A rejected write (crosses the lease end) changes nothing.
    rej = store.write(1, 120, 140, pat(0x58, 20), "rej1")
    assert rej["status"] == "rejected"
    rep = store.forensics(120, 140)
    idx = seg_index(rep)
    assert idx[(120, 128)]["state"] == "source"
    assert idx[(120, 128)]["source"]["request_id"] == "w1"
    assert idx[(128, 140)]["state"] == "unknown"

    # Same request id replay with different payload returns the cached result
    # and must not re-attribute or overwrite anything.
    replay = store.write(1, 0, 128, pat(0xFF, 128), "w1")
    assert replay["replayed"] is True
    assert store.forensics(0, 128)["hex"] == "41" * 128
    rep = store.forensics(0, 128)
    assert all(s["state"] == "source" and s["source"]["request_id"] == "w1"
               for s in rep["segments"])

    # Re-registering the same hold id is a replay, still no event.
    again = store.hold(1, 16, 48, pat(0x58, 32), "h1")
    assert again["replayed"] is True
    event_kinds = [
        r[0] for r in store._connect().execute(
            "SELECT request_id FROM write_events ORDER BY seq"
        ).fetchall()
    ]
    assert event_kinds == ["w1"]


def test_continue_is_attributed_as_continue_in_confirmation_order(store):
    store.acquire("A", 0, 256, "r1")
    store.hold(1, 32, 48, pat(0x31, 16), "hw")
    store.write(1, 0, 32, pat(0x41, 32), "w-head")
    cont = store.continue_hold("hw")
    assert cont["status"] == "written"
    assert cont["event_seq"] > 1
    store.write(1, 48, 64, pat(0x42, 16), "w-after")

    rep = store.forensics(0, 64)
    idx = seg_index(rep)
    head = idx[(0, 32)]["source"]
    assert head["request_id"] == "w-head"
    assert head["method"] == "普通写入"
    assert head["kind"] == "write"
    cont_seg = idx[(32, 48)]["source"]
    assert cont_seg["request_id"] == "hw"
    assert cont_seg["method"] == "续写"
    assert cont_seg["kind"] == "continue"
    assert cont_seg["client_id"] == "A"
    assert idx[(48, 64)]["source"]["request_id"] == "w-after"
    # Confirmation order: w-head seq < hw seq < w-after seq.
    seqs = [idx[r]["source"]["seq"] for r in ((0, 32), (32, 48), (48, 64))]
    assert seqs == sorted(seqs) and len(set(seqs)) == 3
    assert rep["hex"][32 * 2:48 * 2] == "31" * 16


def test_returned_continue_creates_no_source(store):
    store.acquire("A", 0, 1000, "a1")
    store.hold(1, 600, 700, pat(0x58, 100), "hw1")
    store.handoff(1, "B", 650, "ho1")
    out = store.continue_hold("hw1")
    assert out["status"] == "returned"
    rows = store._connect().execute(
        "SELECT kind, request_id FROM write_events"
    ).fetchall()
    assert rows == []
    rep = store.forensics(600, 700)
    assert all(s["state"] == "unknown" for s in rep["segments"])


def test_forensics_validates_range(store):
    with pytest.raises(Exception):
        store.forensics(100, 50)
    with pytest.raises(Exception):
        store.forensics(-1, 10)
    with pytest.raises(Exception):
        store.forensics(0, DISK + 1)


# ------------------------------------------------------------- persistence
def test_forensics_sources_survive_restart(cfg):
    store = Store(cfg)
    store.acquire("A", 0, 256, "rA")
    store.write(1, 0, 64, pat(0x41, 64), "w1")
    store.handoff(1, "B", 64, "h1")
    store.write(2, 64, 128, pat(0x42, 64), "w2")

    reopened = Store(cfg)
    rep = reopened.forensics(0, 128)
    idx = seg_index(rep)
    assert idx[(0, 64)]["source"]["request_id"] == "w1"
    assert idx[(64, 128)]["source"]["request_id"] == "w2"
    assert rep["snapshot"]["ledger_seq"] == 2

    # The monotonic order keeps advancing after restart.
    out = reopened.write(1, 0, 8, pat(0x43, 8), "w3")
    assert out["event_seq"] == 3
    assert Store(cfg).forensics(0, 8)["segments"][0]["source"]["request_id"] == "w3"


# ------------------------------------------------------------- crash handling
def test_partial_crash_bytes_are_marked_verify_only(store):
    """In-process analogue of a torn write followed by a restart."""
    store.acquire("A", 0, 64, "crash-lease")
    store.write(1, 0, 64, pat(0x41, 64), "crash-good")
    # A doomed newer write lands only 30 bytes (8 equal + 22 different) and
    # never commits its event; emulate the surviving image directly.
    with open(store.disk_path, "r+b") as fh:
        fh.seek(0)
        fh.write(bytes([0x41]) * 8 + bytes([0x42]) * 22)
        fh.flush()
        os.fsync(fh.fileno())

    restarted = Store(store._config)
    rep = restarted.forensics(0, 128)
    idx = seg_index(rep)
    assert idx[(0, 8)]["state"] == "source"
    assert idx[(0, 8)]["source"]["request_id"] == "crash-good"
    verify = idx[(8, 30)]
    assert verify["state"] == "verify"
    assert verify["mismatch_count"] == 22
    assert verify["last_source"]["request_id"] == "crash-good"
    assert verify["mismatches"][0] == {
        "offset": 8, "actual": "42", "expected": "41"
    }
    assert idx[(30, 64)]["state"] == "source"
    assert idx[(30, 64)]["source"]["request_id"] == "crash-good"
    assert idx[(64, 128)]["state"] == "unknown"
    assert rep["summary"] == {
        "segments": 4, "source_bytes": 42, "unknown_bytes": 64, "verify_bytes": 22
    }


def test_crash_during_real_process_exit_script(tmp_path):
    """Run scripts/simulate_interruption.py: worker hard-exits mid-write."""
    data_dir = tmp_path / "crash-data"
    proc = subprocess.run(
        [sys.executable,
         os.path.join(SCRIPTS, "simulate_interruption.py"),
         "--data-dir", str(data_dir), "--disk-bytes", str(DISK), "--json"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(proc.stdout)
    assert report["worker_returncode"] == 137
    assert report["summary"]["verify_bytes"] == 22
    idx = {(s["lo"], s["hi"]): s for s in report["segments"]}
    assert idx[(8, 30)]["state"] == "verify"
    assert idx[(8, 30)]["last_source"]["request_id"] == "crash-good"
    assert idx[(0, 8)]["state"] == "source"
    assert idx[(30, 64)]["state"] == "source"
    assert idx[(64, 128)]["state"] == "unknown"
    # The volume files really persist for a later restart query.
    assert os.path.exists(data_dir / "disk.img")
    assert os.path.exists(data_dir / "state.db")


# ------------------------------------------------------------- HTTP surface
def test_http_forensics_endpoint(client):
    lease = client.post(
        "/api/leases",
        json={"client_id": "A", "lo": 0, "hi": 256, "request_id": "r1"},
    ).get_json()["lease"]["lease_id"]
    client.post(
        "/api/writes",
        json={"lo": 0, "hi": 8, "text": "SRC-HTTP", "request_id": "w1"},
        headers={"X-Lease-Id": str(lease)},
    )
    resp = client.get("/api/forensics?lo=0&hi=32")
    assert resp.status_code == 200
    rep = resp.get_json()
    assert rep["lo"] == 0 and rep["hi"] == 32 and rep["length"] == 32
    assert rep["snapshot"]["ledger_seq"] == 1
    first = rep["segments"][0]
    assert first["lo"] == 0 and first["hi"] == 8
    assert first["state"] == "source"
    assert first["source"] == {
        "seq": 1,
        "kind": "write",
        "method": "普通写入",
        "client_id": "A",
        "request_id": "w1",
        "lease_id": lease,
    }
    assert rep["segments"][1]["state"] == "unknown"
    bad = client.get("/api/forensics?lo=100&hi=10")
    assert bad.status_code == 400
    missing = client.get("/api/forensics?lo=&hi=10")
    assert missing.status_code == 400


def test_demo_forensics_script_against_live_server(cfg):
    """The shipped console-demo script must pass end-to-end over HTTP."""
    from werkzeug.serving import make_server

    app = create_app(Store(cfg))
    server = make_server("127.0.0.1", 0, app)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        proc = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "demo_forensics.py"),
             f"http://127.0.0.1:{port}"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=REPO_ROOT,
        )
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert "fs-b-same-2" in proc.stdout
        assert "续写" in proc.stdout
        assert "待核对 0B" in proc.stdout
    finally:
        server.shutdown()


def test_forensics_under_concurrent_writers_never_corrupts_partition(store):
    store.acquire("A", 0, DISK, "a1")
    errors = []

    def writer(offset):
        try:
            for i in range(10):
                store.write(
                    1, offset, offset + 16,
                    pat((offset // 16) % 251, 16),
                    f"cw-{offset}-{i}",
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def reader():
        try:
            for _ in range(20):
                rep = store.forensics(0, DISK)
                covered = sum(s["length"] for s in rep["segments"])
                assert covered == DISK
                assert rep["length"] == DISK
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i * 16,))
               for i in range(20)]
    readers = [threading.Thread(target=reader) for _ in range(3)]
    for t in threads + readers:
        t.start()
    for t in threads + readers:
        t.join()
    assert not errors
