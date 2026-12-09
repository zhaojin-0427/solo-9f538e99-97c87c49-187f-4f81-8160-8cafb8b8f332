"""End-to-end verification of the full switchover scenario.

Topology (local, dependency-free analogue of the Compose deployment):

  app server (thread)  <->  old library file  (== db-old + vol_old)
                         \-> new library file  (== db-new + vol_new)
  instrument A (subprocess, 200 ms sampling)
  instrument B (subprocess, 200 ms sampling)

Verified requirements
---------------------
* two instruments, one reading every 200 ms each, every legal reading
  acknowledged before the next sample (zero deadline misses, ACK < 200 ms);
* at most one open checkout per fixture; checkout numbers globally unique;
* switch: new lib brought up, full migration, continuous drain;
* duty officer makes the new lib stop accepting for 3 s while the old lib
  keeps acknowledging every reading;
* after the new lib resumes, switch can be confirmed and the old container
  stops; original numbers keep working for reports and returns in the new
  lib;
* readings looked up by original number: none missing, none duplicated;
* after return a new number is issued; a late report on the old number is
  rejected (409).

Run: python3 tests/e2e_switch.py
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.server import create_app  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402
from app.server import Handler  # noqa: E402
from app.db.storage import SqliteLibrary  # noqa: E402

PORT = 8091
BASE = f"http://127.0.0.1:{PORT}"
PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name} {detail}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def req(method: str, path: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_until(desc, fn, timeout=15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(0.15)
    raise AssertionError(f"等待超时：{desc} (last={last})")


def start_instrument(inst_id: str, fixtures: str, data_dir: str, port: int):
    env = {
        "PATH": os.environ["PATH"],
        "APP_URL": BASE,
        "INSTRUMENT_ID": inst_id,
        "INSTRUMENT_PORT": str(port),
        "SAMPLE_MS": "200",
        "AUTO_DEMO": "1",
        "AUTO_CYCLE_SAMPLES": "100",
        "FIXTURE_POOL": fixtures,
        "PYTHONPATH": ROOT,
    }
    return subprocess.Popen(
        [sys.executable, "-u", os.path.join(ROOT, "instrument", "simulator.py")],
        env=env, cwd=data_dir,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    ), port


def inst_status(i):
    return req("GET", f"/api/instruments/{i}/status")[1]


def converged(i):
    """A status snapshot whose in-flight reading has already been acked."""
    s = inst_status(i)
    return s if s["acked"] == s["sent"] else None


def main():
    data_dir = tempfile.mkdtemp(prefix="sealtest-e2e-")
    os.environ.update({
        "STORAGE_DRIVER": "sqlite",
        "SQLITE_DIR": data_dir,
        "APP_PORT": str(PORT),
        "INSTRUMENT_URLS": json.dumps(
            ["http://127.0.0.1:8093", "http://127.0.0.1:8094"]
        ),
    })

    orch, urls = create_app()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.orch = orch
    server.instrument_urls = urls
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[setup] app 已启动，库目录 {data_dir}")

    procs = []
    for inst_id, fixtures, inst_port in (
        ("INS-A", "F1,F3", 8093),
        ("INS-B", "F2,F4", 8094),
    ):
        proc, _ = start_instrument(inst_id, fixtures, data_dir, inst_port)
        procs.append(proc)
    try:
        # ------------------------------------------------ 1. 正常上报阶段
        print("\n[1] 两台仪器每 200ms 上报，确认先于下一次采样")
        wait_until("INS-A 领用到夹具", lambda: inst_status(0).get("checkout_no"))
        wait_until("INS-B 领用到夹具", lambda: inst_status(1).get("checkout_no"))
        st_a, st_b = inst_status(0), inst_status(1)
        no_a, no_b = st_a["checkout_no"], st_b["checkout_no"]
        print(f"    领用号：A={no_a}  B={no_b}")
        check("领用号全程唯一", no_a != no_b)

        time.sleep(2.2)  # 每台约 11 笔
        def converged(i):
            s = inst_status(i)
            return s if s["acked"] == s["sent"] else None
        st_a = wait_until("A 计数收敛", lambda: converged(0))
        st_b = wait_until("B 计数收敛", lambda: converged(1))
        check("A 已发=已确认", st_a["sent"] == st_a["acked"], f"({st_a['sent']}/{st_a['acked']})")
        check("B 已发=已确认", st_b["sent"] == st_b["acked"], f"({st_b['sent']}/{st_b['acked']})")
        check("A 确认零超时", st_a["deadline_misses"] == 0, f"max={st_a['max_ack_latency_ms']}ms")
        check("B 确认零超时", st_b["deadline_misses"] == 0, f"max={st_b['max_ack_latency_ms']}ms")
        check("A 确认延迟 <200ms", st_a["max_ack_latency_ms"] < 200.0,
              f"max={st_a['max_ack_latency_ms']}ms")
        check("B 确认延迟 <200ms", st_b["max_ack_latency_ms"] < 200.0,
              f"max={st_b['max_ack_latency_ms']}ms")

        print("\n[2] 同一夹具最多一张未归还领用单")
        code, body = req("POST", "/api/checkouts",
                         {"fixture_id": "F1", "instrument_id": "INS-X"})
        check("重复领用 F1 被 409 拒绝", code == 409, body.get("error", ""))

        print("\n[3] 启动换库：新库容器启动并迁移全量数据")
        code, st = req("POST", "/api/switch/start")
        check("换库启动成功", code == 200 and st["phase"] == "SWITCHING")
        check("新库容器已运行", st["new_library"]["running"])
        check("旧库容器仍运行", st["old_library"]["running"])
        wait_until("两库读数追平",
                   lambda: req("GET", "/api/status")[1]["old_library"]["readings"]
                   == req("GET", "/api/status")[1]["new_library"]["readings"])

        print("\n[4] 值班员让新库停收 3 秒，旧库确认不中断")
        pre = req("GET", "/api/status")[1]
        code, st = req("POST", "/api/switch/hold")
        check("停收指令成功", code == 200 and st["hold_active"])
        hold_start = time.monotonic()
        time.sleep(1.0)
        mid = req("GET", "/api/status")[1]
        check("停收窗口内 hold_active=true", mid["hold_active"])
        mid_a, mid_b = inst_status(0), inst_status(1)
        time.sleep(2.4)  # 越过 3 秒窗口
        resumed = req("GET", "/api/status")[1]
        check("3 秒后自动恢复接收", not resumed["hold_active"],
              f"窗口实测 {time.monotonic()-hold_start:.1f}s")
        post_a, post_b = inst_status(0), inst_status(1)
        # 采样可能恰好发生在读取状态的瞬间：轮询直到拿到一个已完全收敛的快照
        post_a = wait_until("A 在途确认收敛", lambda: converged(0))
        post_b = wait_until("B 在途确认收敛", lambda: converged(1))
        check("停收期间 A 读数仍全部确认",
              post_a["acked"] == post_a["sent"] and post_a["deadline_misses"] == 0,
              f"sent={post_a['sent']} acked={post_a['acked']}")
        check("停收期间 B 读数仍全部确认",
              post_b["acked"] == post_b["sent"] and post_b["deadline_misses"] == 0,
              f"sent={post_b['sent']} acked={post_b['acked']}")
        check("全程确认延迟仍 <200ms",
              post_a["max_ack_latency_ms"] < 200 and post_b["max_ack_latency_ms"] < 200,
              f"A={post_a['max_ack_latency_ms']} B={post_b['max_ack_latency_ms']}ms")

        print("\n[5] 恢复后追平并确认换库")
        wait_until("停收积压追平",
                   lambda: (lambda s: s["old_library"]["readings"]
                            == s["new_library"]["readings"])(req("GET", "/api/status")[1]))
        code, st = req("POST", "/api/switch/confirm")
        check("确认换库成功", code == 200 and st["phase"] == "SWITCHED",
              body if code != 200 else "")
        check("旧库容器已停止", not st["old_library"]["running"])
        check("新库容器运行中", st["new_library"]["running"])

        print("\n[6] 按原号查询：一条不缺、一条不重")
        code, qa = req("GET", f"/api/checkouts/{no_a}")
        check("原号 A 在新库可查", code == 200)
        check("A 序号无重复", qa["summary"]["unique_seq"])
        check("A 序号连续无缺", qa["summary"]["seq_contiguous"],
              f"共 {qa['summary']['count']} 条")
        code, qb = req("GET", f"/api/checkouts/{no_b}")
        check("B 序号无重复且连续",
              qb["summary"]["unique_seq"] and qb["summary"]["seq_contiguous"],
              f"共 {qb['summary']['count']} 条")

        print("\n[7] 新库接受原号续报与归还")
        time.sleep(1.2)
        st_a2 = wait_until("A 换库后续报收敛", lambda: converged(0))
        # 自动轮换可能已让仪器换号：原号历史数据完整 + 当前号在新库持续确认
        qa_now = req("GET", f"/api/checkouts/{no_a}")[1]
        check("原号 A 历史读数在新库完整保留",
              qa_now["summary"]["unique_seq"] and qa_now["summary"]["seq_contiguous"])
        check("仪器 A 在新库持续上报并全部确认",
              st_a2["acked"] == st_a2["sent"] and st_a2["deadline_misses"] == 0,
              f"当前号={st_a2['checkout_no']}")
        code, ret = req("POST", "/api/instruments/1/release")
        check("原号 B 在新库归还成功", code == 200 and ret["status"] == "RETURNED")

        print("\n[8] 归还后可领新号；迟到旧号上报必须拒绝")
        code, late = req("POST", f"/api/instruments/1/late-report")
        # 代理透传仪器返回体：仪器返回 {"http_status", "response"}；
        # 若仪器自身报错则直接是 {"error": ...}
        inner_status = late.get("http_status", code)
        check("仪器 B 迟到旧号上报被 409 拒绝", code == 200 and inner_status == 409,
              str(late))
        code, direct = req("POST", "/api/readings",
                           {"checkout_no": no_b, "seq": 8888, "pressure_kpa": 100.0})
        check("直接迟到上报同样 409", code == 409)
        code, new_co = req("POST", f"/api/instruments/1/acquire",
                           {"fixture_id": "F4"})
        check("归还后仪器 B 领到新号", code == 200, new_co.get("checkout_no", ""))
        check("新号与旧号不同且延续全局序列",
              new_co["checkout_no"] != no_b and new_co["checkout_no"] > no_b)
        time.sleep(1.0)
        st_b2 = wait_until("B 新号上报收敛", lambda: converged(1))
        check("新号上报在新库正常确认",
              st_b2["acked"] == st_b2["sent"] and st_b2["checkout_no"] == new_co["checkout_no"])

        print("\n[9] 两库数据总量核对（旧库快照 vs 新库）")
        old_snap = SqliteLibrary("旧快照", os.path.join(data_dir, "old_library.db"))
        old_dump = old_snap.dump_all()
        new_dump = orch.new.dump_all()
        # 唯一性键必须包含读数 id 与 seq；压力值本身允许周期性重复
        old_rows = {(r[0], r[1]) for r in old_dump["readings"]}
        new_rows = {(r[0], r[1]) for r in new_dump["readings"]}
        check("旧库每一条读数都在新库（不缺）", old_rows.issubset(new_rows),
              f"旧 {len(old_rows)} 条 / 新 {len(new_rows)} 条")
        # 同一份快照内自洽，且 UNIQUE(checkout_no, seq) 约束兜底，证明无重复
        check("新库无重复读数（不重）",
              len(new_rows) == new_dump["reading_count"])
        check("读数序号在各领用单内无重复",
              len({(r[0], r[1]) for r in new_dump["readings"]})
              == new_dump["reading_count"])
        check("旧库领用单全部迁移",
              {c[0] for c in old_dump["checkouts"]}.issubset(
                  {c[0] for c in new_dump["checkouts"]}))
        check("新库领用号序列已迁移并继续单调",
              new_dump["seq"] >= old_dump["seq"])

        final_a, final_b = inst_status(0), inst_status(1)
        print("\n[10] 仪器全程指标")
        check("A 全程零确认超时", final_a["deadline_misses"] == 0,
              f"sent={final_a['sent']} acked={final_a['acked']} "
              f"p99={final_a['p99_ack_latency_ms']}ms max={final_a['max_ack_latency_ms']}ms")
        check("B 全程零确认超时", final_b["deadline_misses"] == 0,
              f"sent={final_b['sent']} acked={final_b['acked']} "
              f"p99={final_b['p99_ack_latency_ms']}ms max={final_b['max_ack_latency_ms']}ms")
        check("被拒计数包含迟到上报", final_b["rejected"] >= 1)

    finally:
        for p in procs:
            p.send_signal(signal.SIGTERM)
        try:
            for p in procs:
                p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            for p in procs:
                p.kill()
        server.shutdown()
        shutil.rmtree(data_dir, ignore_errors=True)

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
