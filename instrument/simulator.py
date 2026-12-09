"""Simulated pressure instrument (one container per instrument).

Behaviour
---------
* After receiving a fixture (checkout number) it samples every 200 ms.
* Every legal reading must be acknowledged before the next sample.  The
  reporter thread keeps a strict "one in flight" rule: it does not advance
  to seq N+1 until seq N got an ACK (duplicate ACKs count as ACK), retrying
  in-place so the requirement holds even through the 3 s library hold.
* Returning a fixture stops reporting; the number can then be re-issued.
* A "late report" against a returned number is deliberately sent to prove
  the library rejects it (409).
* Auto-demo mode periodically returns fixtures and checks out new ones so
  the whole lifecycle is visible without manual clicks.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

APP_URL = os.environ.get("APP_URL", "http://app:8000")
INSTRUMENT_ID = os.environ.get("INSTRUMENT_ID", "INS-?")
SAMPLE_MS = int(os.environ.get("SAMPLE_MS", "200"))
AUTO_DEMO = os.environ.get("AUTO_DEMO", "1") == "1"
AUTO_CYCLE_SAMPLES = int(os.environ.get("AUTO_CYCLE_SAMPLES", "30"))
FIXTURE_POOL = os.environ.get("FIXTURE_POOL", "F1,F2").split(",")

_PARSED = urlparse(APP_URL)


class AppClient:
    """Keep-alive HTTP client: one persistent connection per thread.

    Reusing the TCP connection removes connect() latency from the hot
    200 ms reporting path; a broken connection is transparently rebuilt.
    """

    def __init__(self):
        self._local = threading.local()

    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = http.client.HTTPConnection(
                _PARSED.hostname, _PARSED.port, timeout=0.15
            )
            self._local.conn = conn
        return conn

    def request(self, method: str, path: str, payload: dict | None = None,
                timeout: float = 0.15):
        data = json.dumps(payload).encode() if payload is not None else None
        try:
            conn = self._conn()
            conn.timeout = timeout
            conn.request(method, path, body=data,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode())
            return resp.status, body
        except Exception:
            # Rebuild once and retry immediately on a dead connection.
            try:
                self._local.conn.close()
            except Exception:
                pass
            self._local.conn = None
            conn = http.client.HTTPConnection(
                _PARSED.hostname, _PARSED.port, timeout=timeout
            )
            self._local.conn = conn
            conn.request(method, path, body=data,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode())


CLIENT = AppClient()


def _request(method: str, path: str, payload: dict | None = None, timeout: float = 5.0):
    try:
        return CLIENT.request(method, path, payload, timeout=timeout)
    except http.client.HTTPException as exc:
        return 0, {"error": str(exc)}
    except OSError as exc:
        return 0, {"error": str(exc)}


class Instrument:
    def __init__(self):
        self.lock = threading.RLock()
        self.checkout_no = None
        self.fixture_id = None
        self.seq = 0
        self.acked = 0
        self.sent = 0
        self.duplicate_acks = 0
        self.rejected = 0
        self.ack_latencies_ms: list[float] = []
        self.max_ack_latency_ms = 0.0
        self.deadline_misses = 0
        self.last_error = None
        self.auto_demo = AUTO_DEMO
        self._stop = threading.Event()
        self._returned_numbers: set[str] = set()

    # ---------------------------------------------------------- lifecycle
    def acquire(self, fixture_id: str) -> dict:
        with self.lock:
            if self.checkout_no:
                raise RuntimeError(f"仪器已持有领用单 {self.checkout_no}，请先归还")
            status, body = _request(
                "POST", "/api/checkouts",
                {"fixture_id": fixture_id, "instrument_id": INSTRUMENT_ID},
            )
            if status != 200:
                raise RuntimeError(body.get("error", "领用失败"))
            self.checkout_no = body["checkout_no"]
            self.fixture_id = fixture_id
            self.seq = 0
            self._stop.clear()
            return body

    def release(self) -> dict:
        with self.lock:
            no = self.checkout_no
            if not no:
                raise RuntimeError("当前没有持有中的领用单")
            self._stop.set()
            status, body = _request("POST", "/api/returns", {"checkout_no": no})
            if status != 200:
                self._stop.clear()
                raise RuntimeError(body.get("error", "归还失败"))
            self._returned_numbers.add(no)
            self.checkout_no = None
            self.fixture_id = None
            return body

    def late_report(self) -> dict:
        """Send one reading on an already-returned number; expect rejection."""
        if not self._returned_numbers:
            raise RuntimeError("尚无已归还的领用号可用于迟到上报测试")
        no = sorted(self._returned_numbers)[-1]
        status, body = _request(
            "POST", "/api/readings",
            {"checkout_no": no, "seq": 999_999, "pressure_kpa": 101.0},
        )
        if status in (400, 404, 409):
            with self.lock:
                self.rejected += 1
        return {"checkout_no": no, "http_status": status, "response": body}

    def pressure(self, seq: int) -> float:
        # A plausible气密性试验压力曲线，限制在 0~2000 kPa 合法区间内。
        value = 950 + 600 * math.sin(seq / 12.0) + (seq % 7) * 3.5
        return round(max(0.0, min(2000.0, value)), 3)

    # ------------------------------------------------------------- reporter
    def _report_with_ack_deadline(self) -> bool:
        """Send seq and block until ACK, retrying before each 200 ms deadline.

        Returns True if the ACK arrived before the next sampling instant.
        Every attempt uses a sub-slot timeout so a stalled/slow request can
        still be retried inside the same 200 ms slot.
        """
        slot = SAMPLE_MS / 1000.0
        deadline = time.monotonic() + slot
        attempt = 0
        start = time.monotonic()
        while True:
            attempt += 1
            # 单次请求必须在采样槽内返回，失败才来得及同槽重试
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self.lock:
                    self.deadline_misses += 1
                    self.last_miss_detail = {
                        "seq": self.seq, "attempts": attempt,
                        "last_status": status, "last_error": body.get("error"),
                        "over_ms": round(-remaining * 1000, 1),
                    }
                    print(f"[{INSTRUMENT_ID}] MISS {self.last_miss_detail}", flush=True)
                return False
            try:
                status, body = _request(
                    "POST", "/api/readings",
                    {
                        "checkout_no": self.checkout_no,
                        "seq": self.seq,
                        "pressure_kpa": self.pressure(self.seq),
                    },
                    timeout=min(0.15, remaining * 0.8),
                )
            except Exception as exc:
                self.last_error = str(exc)
                status, body = 0, {"error": str(exc)}

            if status == 200:
                latency = (time.monotonic() - start) * 1000
                with self.lock:
                    self.ack_latencies_ms.append(latency)
                    self.max_ack_latency_ms = max(self.max_ack_latency_ms, latency)
                    if body.get("duplicate"):
                        self.duplicate_acks += 1
                    self.acked += 1
                ok = time.monotonic() <= deadline
                if not ok:
                    with self.lock:
                        self.deadline_misses += 1
                return ok

            if status in (400, 404, 409):
                # A permanent rejection (e.g. returned number): do not retry.
                with self.lock:
                    self.rejected += 1
                self.last_error = body.get("error")
                return False

            # Transient: retry inside the same slot while time remains.
            time.sleep(0.01)

    def reporter_loop(self):
        next_tick = time.monotonic()
        samples_in_cycle = 0
        while True:
            time.sleep(max(0.0, next_tick - time.monotonic()))
            with self.lock:
                active_no = self.checkout_no
            if not active_no or self._stop.is_set():
                # 空闲时也要重新对齐节拍，避免休眠累积漂移
                next_tick = time.monotonic() + SAMPLE_MS / 1000.0
                continue
            with self.lock:
                self.seq += 1
                self.sent += 1
            self._report_with_ack_deadline()
            # 以 ACK 完成时刻重新对齐下一节拍：重试不产生节拍漂移，
            # 保证相邻两次采样间隔恒为 200ms（ACK 先于下一次采样）
            next_tick = time.monotonic() + SAMPLE_MS / 1000.0
            samples_in_cycle += 1
            if self.auto_demo and samples_in_cycle >= AUTO_CYCLE_SAMPLES:
                samples_in_cycle = 0
                self._auto_rotate()

    def _auto_rotate(self):
        """Return current fixture and take another one (proves number reuse)."""
        with self.lock:
            if not self.checkout_no:
                return
            no = self.checkout_no
        try:
            self.release()
            time.sleep(0.1)
            fixture = FIXTURE_POOL[(self.acked // AUTO_CYCLE_SAMPLES) % len(FIXTURE_POOL)]
            self.acquire(fixture)
            print(f"[{INSTRUMENT_ID}] 自动轮换：归还 {no}，新领 {self.checkout_no}", flush=True)
        except Exception as exc:
            self.last_error = f"自动轮换失败：{exc}"

    def status(self) -> dict:
        with self.lock:
            p99 = 0.0
            if self.ack_latencies_ms:
                ordered = sorted(self.ack_latencies_ms)
                p99 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]
            return {
                "instrument_id": INSTRUMENT_ID,
                "checkout_no": self.checkout_no,
                "fixture_id": self.fixture_id,
                "next_seq": self.seq + 1 if self.checkout_no else None,
                "sent": self.sent,
                "acked": self.acked,
                "duplicate_acks": self.duplicate_acks,
                "rejected": self.rejected,
                "deadline_misses": self.deadline_misses,
                "max_ack_latency_ms": round(self.max_ack_latency_ms, 1),
                "p99_ack_latency_ms": round(p99, 1),
                "sample_interval_ms": SAMPLE_MS,
                "auto_demo": self.auto_demo,
                "last_error": self.last_error,
                "last_miss_detail": getattr(self, "last_miss_detail", None),
            }


INSTRUMENT = Instrument()


class InstrumentHandler(BaseHTTPRequestHandler):
    server_version = "Instrument/1.0"

    def log_message(self, *_):
        pass

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length).decode()) if length else {}

    def do_GET(self):
        if self.path == "/status":
            return self._json(INSTRUMENT.status())
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            body = self._body()
            if self.path == "/acquire":
                return self._json(INSTRUMENT.acquire(body["fixture_id"]))
            if self.path == "/release":
                return self._json(INSTRUMENT.release())
            if self.path == "/late-report":
                return self._json(INSTRUMENT.late_report())
            self._json({"error": "not found"}, 404)
        except KeyError as exc:
            self._json({"error": f"缺少参数 {exc}"}, 400)
        except Exception as exc:
            self._json({"error": str(exc)}, 409)


def main():
    # Bootstrap: take the first fixture once the app is reachable.
    started = False
    for _ in range(60):
        try:
            INSTRUMENT.acquire(FIXTURE_POOL[0])
            started = True
            break
        except Exception:
            time.sleep(1)
    if not started:
        print(f"[{INSTRUMENT_ID}] 启动领用失败，稍后可手动领用", flush=True)

    threading.Thread(target=INSTRUMENT.reporter_loop, daemon=True).start()
    port = int(os.environ.get("INSTRUMENT_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), InstrumentHandler)
    print(f"[{INSTRUMENT_ID}] 模拟仪器已启动，采样间隔 {SAMPLE_MS} ms，端口 {port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
