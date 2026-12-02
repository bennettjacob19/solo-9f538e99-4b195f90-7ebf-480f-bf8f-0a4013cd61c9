"""Console demo for the byte-source forensics feature over real HTTP.

Usage (service running via ``docker compose up --build``):

    python3 scripts/demo_forensics.py http://127.0.0.1:8000

The script stages a compact scene inside disk range [0, 256) with two recovery
clients and then calls ``GET /api/forensics``.  The printed segment list is
exactly what the operator sees in the 「字节来源追查 · 盘面取证」 panel when
they enter ``lo=0``, ``hi=256`` and click 「追查来源」.

The scene exercises every attribution rule:

* interleaved overwrites by A and B after a handoff;
* a newer write with byte-identical content wins the source (fs-b-same-2);
* a parked hold (fs-hold-a / fs-hold-b) changes nothing until continued;
* a cross-boundary rejected write (fs-rej-cross) changes nothing;
* a same-request replay (fs-b-same-2 retry) changes nothing;
* hold continuations are attributed as 「续写」 in confirmation order;
* never-written tail bytes stay 「未知」.

For the mid-write crash / 待核对 path see ``scripts/simulate_interruption.py``.
The service must run on a fresh volume for this script (it refuses an already
populated disk); with Docker: ``docker compose down -v && docker compose up -d``.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
RANGE_LO, RANGE_HI = 0, 256


def call(method: str, path: str, body=None, headers=None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"_status": exc.code, **json.loads(exc.read())}
    except urllib.error.URLError as exc:
        raise SystemExit(f"cannot reach {BASE}: {exc.reason}") from None


def hexpat(byte: int, length: int) -> str:
    return (bytes([byte]) * length).hex()


def write(lease: int, lo: int, hi: int, payload: dict, request_id: str) -> dict:
    body = {"lease_id": lease, "lo": lo, "hi": hi, "request_id": request_id, **payload}
    return call("POST", "/api/writes", body, {"X-Lease-Id": str(lease)})


def print_segments(rep: dict) -> None:
    print()
    print(f"== /api/forensics [{rep['lo']}, {rep['hi']}) "
          f"snapshot ledger_seq=#{rep['snapshot']['ledger_seq']} ==")
    print(f"   disk ascii: {rep['ascii']!r}")
    print("-" * 104)
    header = f"{'区间':>14} {'长度':>4}  {'判定':<6} {'客户端':<8} {'请求号':<18} {'方式':<6} 说明"
    print(header)
    print("-" * 104)
    for seg in rep["segments"]:
        rng = f"[{seg['lo']},{seg['hi']})"
        if seg["state"] == "source":
            src = seg["source"]
            note = f"账本#{src['seq']} 确认"
            print(f"{rng:>14} {seg['length']:>4}  {'已溯源':<6} "
                  f"{src['client_id']:<8} {src['request_id']:<18} "
                  f"{src['method']:<6} {note}")
        elif seg["state"] == "verify":
            src = seg["last_source"]
            print(f"{rng:>14} {seg['length']:>4}  {'待核对':<6} "
                  f"{src['client_id']:<8} {src['request_id']:<18} "
                  f"{src['method']:<6} 不符 {seg['mismatch_count']}B "
                  f"(如 {seg['mismatches'][:3]})")
        else:
            print(f"{rng:>14} {seg['length']:>4}  {'未知':<6} {'—':<8} "
                  f"{'—':<18} {'—':<6} 无已确认写入记录")
    print("-" * 104)
    s = rep["summary"]
    print(f"汇总: {s['segments']} 段 | 已溯源 {s['source_bytes']}B | "
          f"未知 {s['unknown_bytes']}B | 待核对 {s['verify_bytes']}B")


def main() -> None:
    health = call("GET", "/api/health")
    print("health:", health)
    if call("GET", "/api/leases")["leases"]:
        raise SystemExit(
            "disk already has leases; use a fresh volume for the demo "
            "(docker compose down -v && docker compose up -d), "
            "or point the script at a fresh DATA_DIR instance."
        )

    # t1: A claims the whole demo range.
    lease_a = call("POST", "/api/leases",
                   {"client_id": "A", "lo": 0, "hi": RANGE_HI,
                    "request_id": "fs-lease-A"})["lease"]["lease_id"]
    print(f"t1  A 申领锁 {lease_a} 覆盖 [0,{RANGE_HI})")

    # t2: A lays a broad base over [0,64).
    out = write(lease_a, 0, 64, {"data_hex": hexpat(0x41, 64)}, "fs-a1")
    print("t2  A 普通写入 [0,64) 0x41×64 fs-a1 ->", out["status"],
          "event #", out.get("event_seq"))

    # t3: hand the tail [64,256) to B in one transaction.
    ho = call("POST", f"/api/leases/{lease_a}/handoff",
              {"to_client": "B", "split": 64, "request_id": "fs-h1"})
    lease_b = ho["new_lease"]["lease_id"]
    print(f"t3  移交 split=64: A 锁{lease_a} 缩为 [0,64); "
          f"B 新锁 {lease_b} 覆盖 [64,{RANGE_HI})")

    # t4: B writes [64,128).
    out = write(lease_b, 64, 128, {"data_hex": hexpat(0x42, 64)}, "fs-b1")
    print("t4  B 普通写入 [64,128) 0x42×64 fs-b1 ->", out["status"])

    # t5: A overwrites [0,32) with a newer write (interleaved overwrite).
    out = write(lease_a, 0, 32, {"data_hex": hexpat(0x43, 32)}, "fs-a2")
    print("t5  A 普通写入 [0,32) 0x43×32 fs-a2 ->", out["status"],
          "（比 fs-a1 更晚确认，[0,32) 来源换成 fs-a2）")

    # t6/t7: B writes the SAME bytes to [64,72) under two request ids.
    same = {"text": "SAMEBYTE"}
    out1 = write(lease_b, 64, 72, same, "fs-b-same-1")
    out2 = write(lease_b, 64, 72, same, "fs-b-same-2")
    print("t6  B 普通写入 [64,72) 'SAMEBYTE' fs-b-same-1 ->", out1["status"])
    print("t7  B 普通写入 [64,72) 'SAMEBYTE' fs-b-same-2 ->", out2["status"],
          "（字节完全相同，但新请求确认更晚，来源以 fs-b-same-2 为准）")

    # t8: A parks [32,48) before touching the disk -- source must not move.
    parked = call("POST", "/api/holds",
                  {"lease_id": lease_a, "lo": 32, "hi": 48,
                   "text": "PARKED!!", "pad_byte": 0x2E,
                   "request_id": "fs-hold-a"},
                  {"X-Lease-Id": str(lease_a)})
    print("t8  A 登记暂停写入 [32,48) fs-hold-a ->", parked["status"],
          "（只登记，盘面与来源不变）")

    # t9: A attempts [60,72), crossing the handoff boundary -> whole reject.
    rej = write(lease_a, 60, 72, {"data_hex": hexpat(0x58, 12)}, "fs-rej-cross")
    print("t9  A 越界写 [60,72) fs-rej-cross ->", rej["status"],
          "（整笔拒绝，一个字节也不写，来源不变）")

    # t10: same-request replays return the cached result and add no event.
    replay = write(lease_b, 64, 72, same, "fs-b-same-2")
    hold_replay = call("POST", "/api/holds",
                       {"lease_id": lease_a, "lo": 32, "hi": 48,
                        "text": "PARKED!!", "pad_byte": 0x2E,
                        "request_id": "fs-hold-a"},
                       {"X-Lease-Id": str(lease_a)})
    print("t10 同号重放 fs-b-same-2 -> replayed =", replay.get("replayed"),
          "；fs-hold-a 登记重放 ->", hold_replay.get("status"),
          "（都不产生新来源）")

    # t11: continue A's parked write; it still fits -> confirmed 续写.
    cont_a = call("POST", "/api/holds/fs-hold-a/continue")
    print("t11 续写 fs-hold-a [32,48) ->", cont_a["status"],
          "event #", cont_a.get("event_seq"), "（方式记为 续写）")

    # t12: A writes [48,64) after the continuation.
    out = write(lease_a, 48, 64, {"data_hex": hexpat(0x44, 16)}, "fs-a3")
    print("t12 A 普通写入 [48,64) 0x44×16 fs-a3 ->", out["status"])

    # t13/t14: B parks [128,160), another B write proceeds meanwhile,
    # then the parked write continues as 续写.
    call("POST", "/api/holds",
         {"lease_id": lease_b, "lo": 128, "hi": 160,
          "data_hex": hexpat(0x50, 32), "request_id": "fs-hold-b"},
         {"X-Lease-Id": str(lease_b)})
    out = write(lease_b, 160, 192, {"data_hex": hexpat(0x45, 32)}, "fs-b2")
    print("t13 B 暂停 [128,160) fs-hold-b；其间 B 普通写 [160,192) fs-b2 ->",
          out["status"])
    cont_b = call("POST", "/api/holds/fs-hold-b/continue")
    print("t14 续写 fs-hold-b [128,160) ->", cont_b["status"],
          "event #", cont_b.get("event_seq"))

    print("\n现在请在操作台「字节来源追查 · 盘面取证」填入 lo=0 hi=256 后点"
          "「追查来源」（或点「示例区间 [0,256)」）。")
    rep = call("GET", f"/api/forensics?lo={RANGE_LO}&hi={RANGE_HI}")
    print_segments(rep)

    # Machine-readable check used by the end-to-end pytest as well.
    keys = [(s["lo"], s["hi"], s["state"],
             (s["source"] or s.get("last_source") or {}).get("request_id"))
            for s in rep["segments"]]
    assert (0, 32, "source", "fs-a2") in keys
    assert (32, 48, "source", "fs-hold-a") in keys
    assert (48, 64, "source", "fs-a3") in keys
    assert (64, 72, "source", "fs-b-same-2") in keys
    assert (72, 128, "source", "fs-b1") in keys
    assert (128, 160, "source", "fs-hold-b") in keys
    assert (160, 192, "source", "fs-b2") in keys
    assert (192, 256, "unknown", None) in keys
    methods = {s["source"]["request_id"]: s["source"]["method"]
               for s in rep["segments"] if s["state"] == "source"}
    assert methods["fs-hold-a"] == "续写"
    assert methods["fs-hold-b"] == "续写"
    assert methods["fs-a2"] == "普通写入"
    assert rep["summary"]["verify_bytes"] == 0
    print("\n断言全部通过：交错覆盖、同值新写优先、暂停/拒绝/重放不改来源、"
          "续写归类、未知区间均符合预期。")


if __name__ == "__main__":
    main()
